"""Verify camera timing from shared lighting changes when audio cannot sync."""
from __future__ import annotations

import datetime
import subprocess
import re
import time
import math
import base64
from contextlib import contextmanager
from contextvars import ContextVar
from fractions import Fraction
from pathlib import Path

import numpy as np
from scipy.signal import correlate

from core.ffmpeg import ffprobe, tool_status
from core.media_validation import record_media_path
from core.stages.base import stable_fingerprint

SAMPLE_RATE = 2.0
VERSION = 1
_CHECK_CANCEL = ContextVar("camera_sync_cancel_check", default=lambda: None)


@contextmanager
def cancellation_checks(check):
    token = _CHECK_CANCEL.set(check)
    try:
        check()
        yield
        check()
    finally:
        _CHECK_CANCEL.reset(token)


def _run_media(command, *, timeout):
    """Drain both pipes while allowing the owning wizard to stop FFmpeg."""
    check = _CHECK_CANCEL.get()
    check()
    started = time.monotonic()
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            while True:
                check()
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=min(.25, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            check()
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        except BaseException:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise


def recording_time(record):
    """Read the recording clock, never filesystem copy/modification times."""
    metadata = ffprobe(record_media_path(record))
    tags = [metadata.get("format", {}).get("tags", {})]
    tags.extend(stream.get("tags", {}) for stream in metadata.get("streams", []))
    for item in tags:
        value = item.get("creation_time")
        if value:
            try:
                parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    return parsed.timestamp()
            except (ValueError, TypeError):
                pass
    return None


def recording_timecode(record):
    metadata = ffprobe(record_media_path(record))
    streams = metadata.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
    try:
        fps = float(Fraction(video.get("avg_frame_rate") or video.get("r_frame_rate") or "0"))
    except (ValueError, ZeroDivisionError):
        return None
    tags = [metadata.get("format", {}).get("tags", {})]
    tags.extend(stream.get("tags", {}) for stream in streams)
    for item in tags:
        # Drop-frame clocks require their exact camera convention. Leave
        # them unverified instead of treating semicolon timecode as 30 fps.
        match = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2}):(\d{2})", str(item.get("timecode") or ""))
        if match is None or fps <= 0:
            continue
        hour, minute, second, frame = map(int, match.groups())
        if hour < 24 and minute < 60 and second < 60 and frame < round(fps):
            return hour * 3600 + minute * 60 + second + frame / fps
    return None


def lighting_profile(record, cache_root):
    path = Path(record_media_path(record))
    stamp = path.stat()
    key = stable_fingerprint({"path": str(path), "size": stamp.st_size,
                              "mtime": stamp.st_mtime_ns, "version": VERSION})
    cache = Path(cache_root) / "visual-sync" / (key + ".npy")
    if cache.is_file():
        return np.load(cache, allow_pickle=False)
    executable = tool_status().get("ffmpeg_path")
    if not executable:
        raise RuntimeError("FFmpeg is required for visual synchronization")
    # Decode keyframes only. Shared illumination survives different viewpoints;
    # a verified match still requires three distinct temporal landmarks.
    command = [str(executable), "-v", "error", "-nostdin", "-threads", "1",
               "-skip_frame", "nokey", "-i", str(path), "-t", "10800", "-an",
               "-vf", "fps=2,scale=24:14", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    duration = float((ffprobe(str(path)).get("format") or {}).get("duration") or 0)
    result = _run_media(command, timeout=min(1800, max(120, duration * 2)))
    values = np.frombuffer(result.stdout, dtype=np.uint8)
    if values.size % (24 * 14 * 3):
        raise ValueError("Incomplete visual synchronization sample")
    frames = values.reshape(-1, 24 * 14, 3).astype(np.float32) / 255
    rgb = np.mean(frames, axis=1)
    light = np.mean(rgb, axis=1, keepdims=True)
    profile = np.concatenate([rgb / np.maximum(rgb.sum(axis=1, keepdims=True), .03),
                              np.log(np.maximum(light, .01))], axis=1)
    cache.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache.with_suffix(".tmp")
    with temporary.open("wb") as stream:
        np.save(stream, profile, allow_pickle=False)
    temporary.replace(cache)
    return profile


def match_profiles(candidate, reference, expected_offset=None, sample_rate=SAMPLE_RATE):
    """Require unique, agreeing matches in the first/middle/last clip regions."""
    candidate = np.asarray(candidate, dtype=float)
    reference = np.asarray(reference, dtype=float)
    if (candidate.ndim != 2 or reference.ndim != 2
            or candidate.shape[1] != reference.shape[1]
            or not np.isfinite(candidate).all() or not np.isfinite(reference).all()):
        return None
    window = min(120, len(candidate) // 4)
    if window < 20 or len(reference) < window:
        return None
    landmarks = []
    for fraction in (.1, .5, .9):
        start = round((len(candidate) - window) * fraction)
        fragment = candidate[start:start + window]
        scores = []
        for column in range(candidate.shape[1]):
            target = fragment[:, column] - fragment[:, column].mean()
            energy = np.dot(target, target)
            if np.std(fragment[:, column]) < .008:
                continue
            signal = reference[:, column]
            sums = np.r_[0., np.cumsum(signal)]
            squares = np.r_[0., np.cumsum(signal * signal)]
            variance = squares[window:] - squares[:-window] - (sums[window:] - sums[:-window])**2 / window
            numerator = correlate(signal, target, mode="valid", method="fft")
            scores.append(numerator / np.sqrt(np.maximum(variance * energy, 1e-12)))
        if len(scores) < 2:
            return None
        score = np.mean(scores, axis=0)
        offsets = (np.arange(len(score)) - start) / sample_rate
        if expected_offset is not None:
            score[np.abs(offsets - expected_offset) > 2] = -1
        peak = int(np.argmax(score))
        alternatives = score[np.abs(offsets - offsets[peak]) > max(1., window / sample_rate / 4)]
        margin = float(score[peak] - np.max(alternatives)) if alternatives.size else 0.
        if score[peak] < .65 or margin < .08:
            return None
        landmarks.append({"clip_sec": start / sample_rate,
                          "offset_sec": float(offsets[peak]),
                          "correlation": float(score[peak]), "margin": margin})
    offsets = [item["offset_sec"] for item in landmarks]
    if max(offsets) - min(offsets) > max(.08, 1 / sample_rate):
        return None
    return {"offset_sec": float(np.median(offsets)), "landmarks": landmarks,
            "precision_sec": 1 / sample_rate}


def _refine_match(record, reference_record, coarse):
    corrections = []
    for landmark in coarse["landmarks"]:
        clip_start = max(0., landmark["clip_sec"] + 10)
        reference_start = clip_start + coarse["offset_sec"] - 1.5
        if reference_start < 0:
            return None
        profiles = []
        for source, start, duration in ((record, clip_start, 10), (reference_record, reference_start, 13)):
            result = _run_media(
                [tool_status()["ffmpeg_path"], "-v", "error", "-nostdin", "-threads", "1",
                 "-ss", str(start), "-i", record_media_path(source), "-t", str(duration),
                 "-an", "-vf", "fps=25,scale=24:14", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                timeout=90)
            frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 336, 3)
            rgb = frames.astype(float).mean(axis=1) / 255
            profiles.append(np.column_stack([
                rgb / np.maximum(rgb.sum(axis=1, keepdims=True), .03),
                np.log(np.maximum(rgb.mean(axis=1), .01))]))
        refined = match_profiles(*profiles, expected_offset=1.5, sample_rate=25)
        if refined is None:
            return None
        corrections.append(reference_start - clip_start + refined["offset_sec"])
    if max(corrections) - min(corrections) > .08:
        return None
    return {**coarse, "offset_sec": float(np.median(corrections)),
            "precision_sec": .04, "refined_offsets_sec": corrections}


def recover_camera_sync(record, clips, records, cache_root):
    """Try the recording-clock proposal first, then verified visual landmarks."""
    references = [clip for clip in clips.values()
                  if not any(clip.get(key) for key in
                             ("error", "no_audio", "low_confidence", "unstable_sync", "sync_pending"))]
    references.sort(key=lambda clip: abs(float(clip.get("duration_sec") or 0)
                                        - float((record.get("probe") or {}).get("duration") or 0)))
    by_path = {item["path"]: item for item in records}
    candidate = None
    motion_candidate = None
    clock = recording_time(record)
    timecode = recording_timecode(record)
    for clip in references:
        reference_record = by_path.get(clip.get("source_path"))
        if reference_record is None:
            continue
        reference_clock = recording_time(reference_record)
        reference_timecode = recording_timecode(reference_record)
        proposals = []
        if timecode is not None and reference_timecode is not None:
            delta = (timecode - reference_timecode + 43200) % 86400 - 43200
            if abs(delta) <= 10800:
                proposals.append(("timecode_visual_verified", delta))
        if clock is not None and reference_clock is not None and abs(clock - reference_clock) <= 10800:
            proposals.append(("recording_clock_visual_verified", clock - reference_clock))
        from core.stages.base import file_signature
        from server.visual_motion_sync import (VERSION as motion_version, coarse_alignment, sample_profile,
                                                select_landmarks, verify_alignment, verify_other_reference)
        checkpoint = _CHECK_CANCEL.get()
        if motion_candidate is None:
            motion_candidate = sample_profile(record, cache_root, _run_media, checkpoint=checkpoint)
        motion_reference = sample_profile(reference_record, cache_root, _run_media, checkpoint=checkpoint)
        motion_match = None
        motion_method = "visual_motion_verified"
        for proposal_method, expected in [*proposals, ("visual_motion_verified", None)]:
            coarse = coarse_alignment(motion_candidate, motion_reference, expected)
            if coarse:
                motion_match = verify_alignment(record, reference_record, coarse, motion_candidate,
                                                 motion_reference, cache_root, _run_media, checkpoint)
                if motion_match:
                    motion_method = proposal_method.replace("visual_verified", "motion_verified")
                    break
        if motion_match:
            master_offset = float(clip["offset_sec"]) + motion_match["offset_sec"]
            corroboration = []
            for other in references:
                if other is clip or other.get("source_path") not in by_path:
                    continue
                try:
                    check = verify_other_reference(record, by_path[other["source_path"]],
                                                   master_offset - float(other["offset_sec"]),
                                                   motion_match["landmarks"], cache_root, _run_media, checkpoint)
                    if check is None:
                        other_profile = sample_profile(by_path[other["source_path"]], cache_root, _run_media, checkpoint=checkpoint)
                        expected = master_offset - float(other["offset_sec"])
                        overlap = {"offset_sec": expected, "overlap_start": max(0., -expected),
                                   "overlap_end": min(len(motion_candidate) / 2, len(other_profile) / 2 - expected)}
                        extra = [{**item, "score": item["coarse_score"]} for item in
                                 select_landmarks(motion_candidate, other_profile, overlap)]
                        check = verify_other_reference(record, by_path[other["source_path"]], expected, sorted(extra, key=lambda item: item["score"], reverse=True)[:3],
                                                       cache_root, _run_media, checkpoint)
                except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
                    continue
                if check:
                    corroboration.append({**check, "reference_clip_id": other.get("clip_id"),
                                          "reference_path": other["source_path"]})
            return {"offset_sec": master_offset, "sync_method": motion_method,
                    "non_audio_sync_verified": True,
                    "visual_verification": {**motion_match, "algorithm_version": motion_version,
                                            "reference_clip_id": clip.get("clip_id"),
                                            "reference_path": clip["source_path"],
                                            "source_signature": file_signature(record_media_path(record)),
                                            "reference_signature": file_signature(record_media_path(reference_record)),
                                            "reference_checks": corroboration}}
        if candidate is None:
            candidate = lighting_profile(record, cache_root)
        reference = lighting_profile(reference_record, cache_root)
        match = None
        method = "visual_lighting"
        for proposal_method, expected in proposals:
            match = match_profiles(candidate, reference, expected)
            if match:
                method = proposal_method
                break
        if match is None:
            match = match_profiles(candidate, reference)
        if match:
            match = _refine_match(record, reference_record, match)
        if match:
            return {"offset_sec": float(clip["offset_sec"]) + match["offset_sec"],
                    "sync_method": method, "non_audio_sync_verified": True,
                    "visual_verification": {**match, "reference_clip_id": clip.get("clip_id"),
                                            "reference_path": clip["source_path"]}}
    return None


def detect_fixed_camera(path, duration):
    """Require stable background geometry at multiple points in the recording."""
    import cv2
    import numpy as np

    if float(duration) < 5:
        return {"fixed": False, "samples": []}
    video = cv2.VideoCapture(str(path))
    samples = []
    try:
        for fraction in (.08, .2, .35, .5, .65, .8, .92):
            at = max(0., float(duration) - 1) * fraction
            frames = []
            for offset in (0., .5):
                video.set(cv2.CAP_PROP_POS_MSEC, (at + offset) * 1000)
                ok, frame = video.read()
                if not ok:
                    break
                gray = cv2.cvtColor(cv2.resize(frame, (320, 180)), cv2.COLOR_BGR2GRAY)
                frames.append(gray)
            if len(frames) != 2:
                continue
            points = cv2.goodFeaturesToTrack(frames[0], 150, .02, 8)
            if points is None or len(points) < 30:
                continue
            followed, status, _ = cv2.calcOpticalFlowPyrLK(frames[0], frames[1], points, None)
            if followed is None or status is None:
                continue
            valid = status.reshape(-1).astype(bool)
            if valid.sum() < 25:
                continue
            transform, inliers = cv2.estimateAffinePartial2D(
                points.reshape(-1, 2)[valid], followed.reshape(-1, 2)[valid],
                method=cv2.RANSAC, ransacReprojThreshold=1.5)
            if transform is None or inliers is None or inliers.mean() < .55:
                continue
            displacement = float(np.linalg.norm(transform[:, 2])) / 320
            rotation = abs(float(np.degrees(np.arctan2(transform[1, 0], transform[0, 0]))))
            scale = abs(float(np.hypot(transform[0, 0], transform[1, 0])) - 1)
            samples.append({"at_sec": at, "displacement": displacement,
                            "rotation_deg": rotation, "scale_change": scale})
    finally:
        video.release()
    stable = [sample for sample in samples if sample["displacement"] < .004
              and sample["rotation_deg"] < .15 and sample["scale_change"] < .002]
    return {"fixed": len(samples) >= 5 and len(stable) / len(samples) >= .85,
            "samples": samples}


def accept_verified_timing(clip, *, method):
    # Legacy no_audio blocks Cut even after a confirmed manual anchor. Keep
    # the physical audio fact separately and clear only that timing blocker.
    # This does not add audio to the file or change the audio master.
    clip["source_audio_missing"] = bool(clip.get("source_audio_missing") or clip.get("no_audio"))
    clip.update(no_audio=False, low_confidence=False, unstable_sync=False,
                sync_pending=False, sync_method=method)
    return clip


def compare_camera_frames(project, candidate_id, reference_id, candidate_sec, reference_sec):
    """Show actual registered frames; choosing a match remains a separate action."""
    from core.stages.sync import load_sync_map, record_for_clip_id
    clips = load_sync_map(project)["clips"]
    if candidate_id == reference_id:
        raise ValueError("Choose a different synchronized reference camera")
    candidate, reference = clips[candidate_id], clips[reference_id]
    if any(reference.get(key) for key in ("error", "no_audio", "low_confidence", "unstable_sync", "sync_pending")):
        raise ValueError("The reference camera needs verified timing")
    times = [float(candidate_sec), float(reference_sec)]
    if any(not math.isfinite(value) or value < 0 for value in times):
        raise ValueError("Choose valid frame times in seconds")
    offset = float(reference["offset_sec"])
    ranges = reference.get("offset_ranges") or []
    if ranges:
        matching = next((span for span in ranges if float(span["clip_start_sec"]) <= times[1] < float(span["clip_end_sec"])), None)
        if matching is None:
            raise ValueError("Choose a frame inside a verified reference range")
        offset = float(matching["offset_sec"])
    master_sec = times[1] + offset
    if not math.isfinite(master_sec) or master_sec < 0:
        raise ValueError("Choose a reference frame after the master audio starts")
    frames = []
    for clip_id, at in zip((candidate_id, reference_id), times):
        record = record_for_clip_id(project, clip_id)
        path = record_media_path(record)
        duration = float(ffprobe(path)["format"]["duration"])
        if at >= duration:
            raise ValueError("The selected frame is beyond the end of the camera recording")
        result = _run_media([tool_status()["ffmpeg_path"], "-v", "error", "-nostdin", "-threads", "1",
                             "-ss", str(at), "-i", path, "-an", "-frames:v", "1",
                             "-vf", "scale=640:360:force_original_aspect_ratio=decrease", "-threads", "1",
                             "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "-"], timeout=20)
        if not result.stdout.startswith(b"\xff\xd8") or len(result.stdout) > 256000:
            raise ValueError("Could not read the selected camera frame")
        frames.append({"filename": Path(record["path"]).name, "time_sec": at,
                       "image": "data:image/jpeg;base64," + base64.b64encode(result.stdout).decode("ascii")})
    return {"candidate": frames[0], "reference": frames[1], "master_sec": master_sec,
            "timing_confirmed": False}


def pending_camera_timing(project):
    from core.fillers import filler_paths
    from core.stages.sync import load_sync_map
    sync = load_sync_map(project, missing_ok=True) or {}
    if not sync:
        return []
    fillers = filler_paths(project)
    result = []
    for record in project.data.get("inputs", {}).get("videos", []):
        if record["path"] in fillers:
            continue
        found = next(((key, clip) for key, clip in sync.get("clips", {}).items()
                      if record["path"] in (clip.get("source_path"), clip.get("path"))), None)
        if found is None or any(found[1].get(key) for key in
                                ("error", "no_audio", "low_confidence", "unstable_sync", "sync_pending")):
            result.append({"filename": Path(record["path"]).name,
                           "clip_id": found[0] if found else None})
    return result


def recover_project_cameras(project, progress):
    from core.stages.sync import load_sync_map, save_sync_map, sync_confidence_threshold
    from core.normalization import global_cache_root
    sync = load_sync_map(project, missing_ok=True)
    if not sync:
        return
    records = project.data.get("inputs", {}).get("videos", [])
    by_path = {record["path"]: record for record in records}
    changed = False
    timing_changed = False
    for clip in sync.get("clips", {}).values():
        if clip.get("manual_override"):
            accept_verified_timing(clip, method="manual_visual_anchor")
            changed = True
            continue
        if clip.get("error") or not any(clip.get(key) for key in ("no_audio", "low_confidence", "unstable_sync", "sync_pending")):
            continue
        record = by_path.get(clip.get("source_path"))
        if record is None:
            continue
        progress(94, "Checking recording time and visual landmarks: " + Path(record["path"]).name)
        try:
            recovered = recover_camera_sync(record, sync["clips"], records, global_cache_root())
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
            clip["visual_sync_error"] = type(exc).__name__
            recovered = None
        if recovered:
            source_audio_missing = bool(clip.get("no_audio"))
            clip.setdefault("audio_confidence", clip.get("confidence"))
            if clip.get("verification"):
                clip.setdefault("audio_verification", clip["verification"])
            clip.update(recovered)
            accept_verified_timing(clip, method=recovered["sync_method"])
            clip["source_audio_missing"] = source_audio_missing
            clip["confidence"] = sync_confidence_threshold(project)
            clip["verification"] = {"method": recovered["sync_method"],
                                    "delta_sec": (recovered.get("visual_verification") or {}).get("max_deviation_sec", 0),
                                    "non_audio": True}
            timing_changed = True
        else:
            clip["sync_pending"] = True
        changed = True
    if changed:
        save_sync_map(project, sync)
    if timing_changed:
        project.mark_all_stale_from("cut")
        project.save()

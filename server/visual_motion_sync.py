"""Automatic cross-view timing from unique motion and separated frame checks."""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from scipy.ndimage import uniform_filter1d
from scipy.signal import correlate

from core.ffmpeg import ffprobe, tool_status
from core.media_validation import record_media_path
from core.stages.base import stable_fingerprint

VERSION = 1
COARSE_FPS = 2
FINE_FPS = 25


def motion_features(frames, fps, *, coarse=False):
    frames = np.asarray(frames, dtype=np.float32) / 255
    frames -= frames.mean(axis=(1, 2), keepdims=True)
    frames /= np.maximum(frames.std(axis=(1, 2, 3), keepdims=True), .02)
    lag = max(1, round(fps * (1.0 if coarse else .08)))
    if len(frames) <= lag:
        return np.empty((0, 5), dtype=np.float32)
    change = np.abs(frames[lag:] - frames[:-lag]).reshape(len(frames) - lag, -1)
    values = np.column_stack([change.mean(axis=1), (change * change).mean(axis=1),
                             *[np.quantile(change, q, axis=1) for q in (.5, .8, .95)]])
    return uniform_filter1d(values, max(1, round(fps * (2 if coarse else .12))), axis=0).astype(np.float32)


def _whiten(values, fps):
    values = np.asarray(values, dtype=float)
    mean = uniform_filter1d(values, max(3, round(60 * fps)), axis=0)
    variance = np.maximum(uniform_filter1d(values * values, max(3, round(60 * fps)), axis=0) - mean * mean, 0)
    return (values - mean) / np.maximum(np.sqrt(variance), .015)


def coarse_alignment(candidate, reference, expected_offset=None, *, fps=COARSE_FPS):
    candidate, reference = np.asarray(candidate), np.asarray(reference)
    if (candidate.ndim != 2 or reference.ndim != 2 or candidate.shape[1] != reference.shape[1]
            or min(len(candidate), len(reference)) < fps * 20
            or not np.isfinite(candidate).all() or not np.isfinite(reference).all()):
        return None
    c, r = _whiten(candidate, fps), _whiten(reference, fps)
    count = correlate(np.ones(len(r)), np.ones(len(c)), "full", method="fft")
    scores = []
    for col in range(c.shape[1]):
        if np.std(c[:, col]) < .02 or np.std(r[:, col]) < .02:
            continue
        numerator = correlate(r[:, col], c[:, col], "full", method="fft")
        a = correlate(r[:, col] ** 2, np.ones(len(c)), "full", method="fft")
        b = correlate(np.ones(len(r)), c[:, col] ** 2, "full", method="fft")
        scores.append(numerator / np.sqrt(np.maximum(a * b, 1e-12)))
    if len(scores) < 3:
        return None
    score = np.mean(scores, axis=0)
    offsets = (np.arange(len(score)) - len(c) + 1) / fps
    allowed = count >= max(fps * 20, min(len(c), len(r)) * .6)
    if expected_offset is not None:
        allowed &= np.abs(offsets - expected_offset) <= 2
    score[~allowed] = -1
    peak = int(score.argmax())
    # Verify global uniqueness even for a clock proposal: repeated beats or
    # codec keyframe cadence cannot become evidence just because a clock agrees.
    unrestricted = np.mean(scores, axis=0)
    alternatives = unrestricted[(count >= max(fps * 20, min(len(c), len(r)) * .6)) &
                                (np.abs(offsets - offsets[peak]) > 3)]
    margin = float(score[peak] - alternatives.max()) if len(alternatives) else 0
    if score[peak] < .45 or margin < .12 or sum(s[peak] >= .35 for s in scores) < 3:
        return None
    offset = float(offsets[peak])
    return {"offset_sec": offset, "score": float(score[peak]), "margin": margin,
            "overlap_start": max(0., -offset),
            "overlap_end": min(len(candidate) / fps, len(reference) / fps - offset)}


def select_landmarks(candidate, reference, alignment, *, fps=COARSE_FPS):
    lo, end = alignment["overlap_start"], alignment["overlap_end"]
    window = min(12., (end - lo) / 8)
    hi = end - window
    proposals = []
    for at in np.arange(lo, hi, max(.5, window / 4)):
        cstart, rstart = round(at * fps), round((at + alignment["offset_sec"]) * fps)
        width = round(window * fps)
        a, b = candidate[cstart:cstart + width], reference[rstart:rstart + width]
        if len(a) != width or len(b) != width:
            continue
        a, b = a - a.mean(0), b - b.mean(0)
        score = np.median(np.sum(a * b, axis=0) /
                          np.sqrt(np.maximum(np.sum(a * a, axis=0) * np.sum(b * b, axis=0), 1e-12)))
        proposals.append((float(score), float(at)))
    selected = []
    for third in range(3):
        lower, upper = lo + (hi - lo) * third / 3, lo + (hi - lo) * (third + 1) / 3
        accepted = 0
        for score, at in sorted((item for item in proposals if lower <= item[1] < upper), reverse=True):
            if all(abs(at - other["clip_sec"]) >= window * 2 for other in selected):
                selected.append({"clip_sec": at, "coarse_score": score, "window_sec": window})
                accepted += 1
                if accepted == 3:
                    break
    return selected


def fine_alignment(candidate, reference, *, fps=FINE_FPS):
    candidate, reference = np.asarray(candidate, dtype=float), np.asarray(reference, dtype=float)
    if min(len(candidate), len(reference)) < fps or len(reference) < len(candidate):
        return None
    scores = []
    for col in range(candidate.shape[1]):
        target = candidate[:, col] - candidate[:, col].mean()
        signal, width = reference[:, col], len(candidate)
        if np.std(target) < 1e-5:
            continue
        sums, squares = np.r_[0., np.cumsum(signal)], np.r_[0., np.cumsum(signal * signal)]
        variance = squares[width:] - squares[:-width] - (sums[width:] - sums[:-width]) ** 2 / width
        scores.append(correlate(signal, target, "valid") /
                      np.sqrt(np.maximum(variance * np.dot(target, target), 1e-12)))
    if len(scores) < 3:
        return None
    score = np.median(scores, axis=0)
    peak = int(score.argmax())
    if not np.isfinite(score[peak]) or score[peak] < .4:
        return None
    return {"offset_sec": peak / fps, "score": float(score[peak])}


def consensus(checks, overlap):
    best = []
    for check in checks:
        group = [item for item in checks if abs(item["offset_sec"] - check["offset_sec"]) <= .08 + 1e-8]
        if len(group) > len(best) or (len(group) == len(best) and sum(v["score"] for v in group) > sum(v["score"] for v in best)):
            best = group
    if (len(best) < 3 or sum(item["score"] >= .5 for item in best) < 3
            or max(v["clip_sec"] for v in best) - min(v["clip_sec"] for v in best) < overlap * .5):
        return None
    values = [v["offset_sec"] for v in best]
    if max(values) - min(values) > .12 + 1e-8:
        return None
    return {"offset_sec": float(np.median(values)), "sample_interval_sec": 1 / FINE_FPS,
            "landmarks": sorted(best, key=lambda item: item["clip_sec"]),
            "max_deviation_sec": float(max(values) - min(values))}


def sample_profile(record, cache_root, run_media, *, start=None, duration=None, checkpoint=lambda: None):
    checkpoint()
    path = Path(record_media_path(record))
    stamp = path.stat()
    coarse = start is None
    key = stable_fingerprint({"path": str(path), "size": stamp.st_size, "mtime": stamp.st_mtime_ns,
                              "version": VERSION, "start": start, "duration": duration, "coarse": coarse})
    cache = Path(cache_root) / "visual-motion" / (key + ".npy")
    if cache.is_file():
        try:
            values = np.load(cache, allow_pickle=False)
            if values.ndim == 2 and values.shape[1] == 5 and np.isfinite(values).all():
                return values
        except (OSError, ValueError):
            pass
    fps, width, height = (COARSE_FPS, 24, 14) if coarse else (FINE_FPS, 96, 54)
    command = [tool_status()["ffmpeg_path"], "-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1"]
    if coarse:
        command += ["-skip_frame", "nokey"]
    else:
        command += ["-ss", str(start)]
    command += ["-i", str(path), "-t", str(duration or 10800), "-an", "-vf", f"fps={fps},scale={width}:{height}",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    length = float(ffprobe(str(path))["format"]["duration"]) if coarse else duration
    raw = run_media(command, timeout=min(1800, max(60, length * 2))).stdout
    checkpoint()
    frames = np.frombuffer(raw, np.uint8).reshape(-1, height, width, 3)
    values = motion_features(frames, fps, coarse=coarse)
    cache.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache.with_suffix(".tmp")
    with temporary.open("wb") as out:
        np.save(out, values, allow_pickle=False)
    temporary.replace(cache)
    return values


def verify_alignment(record, reference_record, alignment, candidate, reference, cache_root, run_media, checkpoint=lambda: None):
    checks = []
    for landmark in select_landmarks(candidate, reference, alignment):
        checkpoint()
        at, window = landmark["clip_sec"], landmark["window_sec"]
        reference_start = at + alignment["offset_sec"] - 2
        if reference_start < 0:
            continue
        c = sample_profile(record, cache_root, run_media, start=at, duration=window, checkpoint=checkpoint)
        r = sample_profile(reference_record, cache_root, run_media, start=reference_start, duration=window + 4, checkpoint=checkpoint)
        match = fine_alignment(c, r)
        if match:
            checks.append({**landmark, "offset_sec": alignment["offset_sec"] - 2 + match["offset_sec"], "score": match["score"]})
        proven = consensus(checks, alignment["overlap_end"] - alignment["overlap_start"])
        if proven:
            return {**alignment, **proven}
    return None


def verify_other_reference(record, reference_record, expected_offset, landmarks, cache_root, run_media, checkpoint=lambda: None):
    """Independent camera/audio anchor corroboration, never a guessed offset."""
    duration = float(ffprobe(record_media_path(reference_record))["format"]["duration"])
    for landmark in sorted(landmarks, key=lambda item: item["score"], reverse=True)[:5]:
        at, window = landmark["clip_sec"], landmark["window_sec"]
        start = at + expected_offset - 2
        if start < 0 or start + window + 4 >= duration:
            continue
        checkpoint()
        c = sample_profile(record, cache_root, run_media, start=at, duration=window, checkpoint=checkpoint)
        r = sample_profile(reference_record, cache_root, run_media, start=start, duration=window + 4, checkpoint=checkpoint)
        match = fine_alignment(c, r)
        if match and match["score"] >= .5 and abs(match["offset_sec"] - 2) <= .1:
            return {"clip_sec": at, "score": match["score"],
                    "offset_sec": expected_offset - 2 + match["offset_sec"],
                    "difference_sec": abs(match["offset_sec"] - 2)}
    return None

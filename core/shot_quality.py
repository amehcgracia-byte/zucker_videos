"""Local deterministic shot-quality scoring for handheld director cameras."""

from __future__ import annotations

import io
import json
import statistics
import threading
from collections import deque
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image

from core.ffmpeg import tool_status
from core.project import Project, atomic_write_json
from core.normalization import global_cache_root
from core.stages.base import stable_fingerprint

SHOT_QUALITY_VERSION = 3
STABILITY_MIN = 0.42  # below this a window counts as "camera moving"
MOVING_MIN_SEC = 0.75  # this much movement inside one shot is visible
SAMPLE_FPS = 2
# Sampling at 2 fps only needs decoded keyframes when a camera writes one at
# least every half second (Sony a6000: every 0.48 s). Decoding only those is
# ~4x faster on long footage; sparser GOPs keep the full decode.
KEYFRAME_SAMPLING_MAX_GOP_SEC = 0.55
# progress(fraction_of_all_sources, detail); it may raise to cancel.
QualityProgress = Callable[[float, str], None]


class _ProgressInterrupted(Exception):
    """Carries an exception raised by the progress callback (e.g. cancel)."""
DIRECTOR_SCORE_THRESHOLD = 0.46


def score_director_window(signals: dict[str, float]) -> tuple[float, list[str]]:
    face = max(0.0, min(1.0, float(signals.get("face_score") or 0.0)))
    stability = 1.0 - max(0.0, min(1.0, float(signals.get("motion") or 0.0)))
    sharpness = max(0.0, min(1.0, float(signals.get("sharpness") or 0.0)))
    exposure = max(0.0, min(1.0, float(signals.get("exposure") or 0.0)))
    score = 0.42 * face + 0.28 * stability + 0.18 * sharpness + 0.12 * exposure
    reasons: list[str] = []
    if face < 0.18:
        reasons.append("no face")
    if stability < STABILITY_MIN:
        reasons.append("camera moving")
    if sharpness < 0.05:
        reasons.append("blur")
    if exposure < 0.42:
        reasons.append("exposure")
    # Expression is an editorial preference, never a repair for unusable footage.
    if score >= DIRECTOR_SCORE_THRESHOLD and not reasons:
        score = min(1., score + .08 * max(0., min(1., float(signals.get('smile_score') or 0))))
    return round(score, 4), reasons


_EXPRESSION_LOCAL = threading.local()


def _smile_score(rgb):
    """Conservative lower-face smile evidence, not a mood/personality label."""
    try:
        import cv2
        if not hasattr(_EXPRESSION_LOCAL, 'detectors'):
            root = Path(cv2.data.haarcascades)
            _EXPRESSION_LOCAL.detectors = (
                cv2.CascadeClassifier(str(root/'haarcascade_frontalface_alt2.xml')),
                cv2.CascadeClassifier(str(root/'haarcascade_smile.xml')))
        face, smile = _EXPRESSION_LOCAL.detectors
        if face.empty() or smile.empty():
            return 0.
        gray = cv2.cvtColor(np.asarray(rgb, dtype=np.uint8), cv2.COLOR_RGB2GRAY)
        for x,y,w,h in face.detectMultiScale(gray,scaleFactor=1.1,minNeighbors=6,minSize=(24,24)):
            mouth = gray[y+int(.45*h):y+h,x:x+w]
            if len(smile.detectMultiScale(mouth,scaleFactor=1.15,minNeighbors=22,
                                        minSize=(max(8,w//4),max(4,h//12)))):
                return 1.
    except (ImportError, AttributeError):
        return 0.
    return 0.


def smile_for_segment(source, start, end):
    windows = (source.get('director_quality') or {}).get('windows') or []
    value = 0.
    for window in windows:
        a=float(window.get('master_start_sec') or 0);b=float(window.get('master_end_sec') or a)
        overlap=max(0.,min(end,b)-max(start,a))
        signals=window.get('signals') or {}
        _,reasons=score_director_window(signals)
        strength=max(0.,min(1.,float(signals.get('smile_score') or 0)))
        # Both expression samples in a two-second window must agree. A real
        # short smile still counts inside a longer shot; neutral seconds must
        # not dilute it away. Tiny boundary overlaps get only a tiny bonus.
        if overlap and not reasons and strength >= .75:
            value=max(value,strength*min(1.,overlap))
    return value


def director_quality_for_segment(source: dict[str, Any], master_start: float, master_end: float) -> dict[str, Any]:
    quality = source.get("director_quality") or {}
    windows = quality.get("windows") or []
    if not windows:
        return {"score": 1.0, "eligible": True, "reasons": []}
    overlaps = []
    for window in windows:
        start = float(window.get("master_start_sec") or 0.0)
        end = float(window.get("master_end_sec") or start)
        overlap = max(0.0, min(master_end, end) - max(master_start, start))
        if overlap > 0:
            overlaps.append((overlap, window))
    if not overlaps:
        return {"score": 1.0, "eligible": True, "reasons": []}
    total = sum(overlap for overlap, _window in overlaps) or 1.0
    # Recompute score and reasons from raw signals so updated thresholds apply
    # even when window data was cached under an older SHOT_QUALITY_VERSION.
    # Eligibility is based on the weighted-average score alone; individual window
    # reasons are surfaced for diagnostics but do not veto an otherwise good segment.
    reasons: dict[str, int] = {}
    weighted_score = 0.0
    moving_seconds = 0.0
    for overlap, window in overlaps:
        signals = window.get("signals")
        if signals and 1.0 - max(0.0, min(1.0, float(signals.get("motion") or 0.0))) < STABILITY_MIN:
            moving_seconds += overlap
        if signals:
            win_score, win_reasons = score_director_window(signals)
            win_eligible = win_score >= DIRECTOR_SCORE_THRESHOLD and not win_reasons
        else:
            win_score = float(window.get("score") or 0.0)
            win_reasons = window.get("reasons") or []
            win_eligible = bool(window.get("eligible", True))
        weighted_score += overlap * win_score
        if not win_eligible:
            for reason in win_reasons or ["low director score"]:
                reasons[str(reason)] = reasons.get(str(reason), 0) + 1
    score = weighted_score / total
    return {
        "score": round(score, 4),
        "eligible": score >= DIRECTOR_SCORE_THRESHOLD,
        "reasons": sorted(reasons, key=lambda key: (-reasons[key], key)),
        # The camera is moving for a noticeable part of the shot.
        "moving": moving_seconds >= MOVING_MIN_SEC or moving_seconds / total >= .34,
    }


def analyze_handheld_director_quality(project: Project, sources: list[dict[str, Any]], progress: QualityProgress | None = None) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    handheld = [source for source in sources if source.get("media_kind") != "photo" and _source_role(source) in {"handheld", "fixed_rear"}]
    done = 0
    for source in sources:
        if source.get("media_kind") == "photo" or _source_role(source) not in {"handheld", "fixed_rear"}:
            output.append(source)
            continue
        name = str(source.get("filename") or Path(str(source.get("source_path") or source.get("path") or "")).name)

        def report(fraction: float, done: int = done, name: str = name) -> None:
            if not progress:
                return
            try:
                progress((done + min(1.0, max(0.0, fraction))) / max(1, len(handheld)),
                         f"{done + 1}/{len(handheld)} · {name}" + (f" {int(fraction * 100)}%" if 0 < fraction < 1 else ""))
            except Exception as exc:
                raise _ProgressInterrupted() from exc

        try:
            report(0.0)
            quality = _analyze_source_quality(project, source, report)
            output.append({**source, "director_quality": quality})
        except _ProgressInterrupted as interrupted:
            # Cancellation must stop the stage, not be recorded as a bad clip.
            raise interrupted.__cause__ from None
        except Exception as exc:
            output.append({**source, "director_quality": {"error": str(exc), "windows": [], "summary": {}}})
        done += 1
    return output


def _quality_media_path(source: dict[str, Any]) -> Path:
    """The file to score: the normalized media ("path") when it exists, else the original.

    Coverage clips carry both. The normalized copy is the timeline the editor cuts on and is
    much lighter than a 4K/HEVC original (iPhone, Sony): scoring the original decoded the
    whole camera file for a few seconds of edit (JÚPITER FOCUS, 2026-11-01: 15-25x slower
    extraction). Scores are taken on 320 px frames, so the smaller copy rates the same."""
    for key in ("path", "source_path"):
        value = source.get(key)
        if value and Path(str(value)).expanduser().exists():
            return Path(str(value)).expanduser()
    return Path(str(source.get("path") or source.get("source_path") or "")).expanduser()


def _analyze_source_quality(project: Project, source: dict[str, Any], report: Callable[[float], None] | None = None) -> dict[str, Any]:
    path = _quality_media_path(source)
    if not path.exists():
        return {"error": "source missing", "windows": [], "summary": {}}
    from core.storage import cache_file_signature
    cache_key = stable_fingerprint(
        {
            "recipe": SHOT_QUALITY_VERSION,
            **cache_file_signature(path),
        }
    )[:24]
    cache_path = global_cache_root() / "shot_quality" / f"{cache_key}.json"
    if cache_path.exists():
        return _retime_quality(json.loads(cache_path.read_text(encoding="utf-8")), float(source.get("offset_sec") or 0.0))
    legacy = project.cache_dir / "shot_quality" / f"{cache_key}.json"
    if legacy.exists():
        quality = _retime_quality(json.loads(legacy.read_text(encoding="utf-8")), 0.0)
        atomic_write_json(cache_path, quality)
        return _retime_quality(quality, float(source.get("offset_sec") or 0.0))
    ffmpeg = tool_status().get("ffmpeg_path")
    if not ffmpeg:
        return {"error": "ffmpeg missing", "windows": [], "summary": {}}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    duration = _source_duration(source)
    frames, error = _extract_quality_frames(str(ffmpeg), path, duration, report)
    if error:
        return {"error": error, "windows": [], "summary": {}}
    quality = _quality_from_frames(frames, 0.0)
    atomic_write_json(cache_path, quality)
    return _retime_quality(quality, float(source.get("offset_sec") or 0.0))


def _source_duration(source: dict[str, Any]) -> float:
    probe = source.get("probe") or {}
    for value in (source.get("duration_sec"), probe.get("duration"), probe.get("duration_sec")):
        try:
            if value and float(value) > 0:
                return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _keyframe_interval(path: Path) -> float | None:
    """Median keyframe spacing over the first seconds, or None when unknown."""
    ffprobe = tool_status().get("ffprobe_path") or "ffprobe"
    try:
        result = subprocess.run(
            [str(ffprobe), "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
             "-show_entries", "frame=pts_time", "-of", "csv=p=0", "-read_intervals", "%+8", str(path)],
            capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    times = sorted(float(line.strip().strip(",")) for line in result.stdout.splitlines()
                   if line.strip().strip(",").replace(".", "", 1).isdigit())
    gaps = [later - earlier for earlier, later in zip(times, times[1:]) if later > earlier]
    return statistics.median(gaps) if len(gaps) >= 3 else None


def _extract_quality_frames(ffmpeg: str, path: Path, duration: float,
                            report: Callable[[float], None] | None) -> tuple[list[bytes], str | None]:
    """2 fps 320 px JPEG samples (the same encoder settings as the cached
    scores), streamed in memory instead of written to the work disk."""
    gop = _keyframe_interval(path)
    decode = ["-skip_frame", "nokey"] if gop is not None and gop <= KEYFRAME_SAMPLING_MAX_GOP_SEC else []
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *decode, "-i", str(path),
               "-vf", f"fps={SAMPLE_FPS},scale=320:-1", "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", "pipe:1"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Drain stderr concurrently: damaged media can fill its pipe before
    # stdout has another JPEG, otherwise both parent and FFmpeg deadlock.
    errors = deque(maxlen=16)
    def drain_errors():
        if process.stderr:
            while chunk := process.stderr.read(4096):
                errors.append(chunk)
    error_reader = threading.Thread(target=drain_errors, daemon=True)
    error_reader.start()
    frames: list[bytes] = []
    buffer = b""
    last_report = 0.0
    try:
        assert process.stdout is not None
        while chunk := process.stdout.read(1 << 16):
            buffer += chunk
            # 0xFFD9 never occurs inside JPEG entropy data (0xFF is stuffed).
            while (end := buffer.find(b"\xff\xd9")) >= 0:
                start = buffer.find(b"\xff\xd8")
                if 0 <= start < end:
                    frames.append(buffer[start:end + 2])
                buffer = buffer[end + 2:]
            if report and time.monotonic() - last_report >= 1.0:
                last_report = time.monotonic()
                report(len(frames) / SAMPLE_FPS / duration if duration else 0.0)
        returncode = process.wait()
        error_reader.join()
        stderr = b"".join(errors).decode(errors="replace")
        if returncode != 0:
            return [], stderr.strip() or "quality frame extraction failed"
    except BaseException:
        process.kill()
        process.wait()
        raise
    finally:
        error_reader.join(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream:
                stream.close()
    return frames, None


def _retime_quality(quality: dict[str, Any], offset: float) -> dict[str, Any]:
    """Source scores are reusable; master timestamps belong to each project."""
    return {**quality, "windows": [
        {**window,
         "master_start_sec": round(offset + float(window["clip_start_sec"]), 3),
         "master_end_sec": round(offset + float(window["clip_end_sec"]), 3)}
        for window in quality.get("windows", [])
    ]}


def _quality_from_frames(frames: list[Path | bytes], offset_sec: float) -> dict[str, Any]:
    samples: list[dict[str, Any]] = []
    previous: np.ndarray | None = None
    from core.scene_tags import available, analyze_frames
    visual_enabled = available()
    visual_samples = {}
    if visual_enabled:
        for start in range(0, len(frames), 32):
            indices = range(start, min(start + 32, len(frames)), 2)
            batch = [
                np.asarray(Image.open(
                    io.BytesIO(frames[i]) if isinstance(frames[i], bytes)
                    else frames[i]
                ).convert("RGB"))
                for i in indices
            ]
            tags = analyze_frames(batch)
            for i, tag in zip(indices, tags):
                visual_samples[i] = tag.get("push_visual", {})
    for index, frame in enumerate(frames):
        image = Image.open(io.BytesIO(frame) if isinstance(frame, bytes) else frame).convert("RGB")
        array = np.asarray(image, dtype=np.float32)
        gray = array.mean(axis=2)
        motion = 0.0 if previous is None else float(np.mean(np.abs(gray - previous)) / 255.0)
        previous = gray
        # Expressions need only one small frame per second; reuse the existing
        # decode and leave the other 2-fps quality samples alone.
        smile = _smile_score(array) if index % SAMPLE_FPS == 0 else None
        samples.append(
            {
                "t": index / 2.0,
                "face_score": _face_like_score(array),
                "motion": min(1.0, motion * 3.0),
                "sharpness": _sharpness_score(gray),
                "exposure": _exposure_score(gray),
                "smile_score": smile,
                "visual": visual_samples.get(index, {}),
            }
        )
    windows = []
    for start_index in range(0, len(samples), 4):
        group = samples[start_index : start_index + 4]
        if not group:
            continue
        signals = {
            "face_score": float(np.mean([item["face_score"] for item in group])),
            "motion": float(np.mean([item["motion"] for item in group])),
            "sharpness": float(np.mean([item["sharpness"] for item in group])),
            "exposure": float(np.mean([item["exposure"] for item in group])),
            "smile_score": (float(np.mean([item['smile_score'] for item in group if item['smile_score'] is not None]))
                            if sum(item['smile_score'] is not None for item in group) >= 2 else 0.),
        }
        visual = [item["visual"] for item in group if item.get("visual")]
        if visual:
            for label in ("logo", "performance", "unwanted"):
                signals["visual_" + label] = float(
                    np.mean([item.get(label, 0.0) for item in visual])
                )
        score, reasons = score_director_window(signals)
        clip_start = group[0]["t"]
        clip_end = group[-1]["t"] + 0.5
        windows.append(
            {
                "clip_start_sec": round(clip_start, 3),
                "clip_end_sec": round(clip_end, 3),
                "master_start_sec": round(offset_sec + clip_start, 3),
                "master_end_sec": round(offset_sec + clip_end, 3),
                "score": score,
                "eligible": score >= DIRECTOR_SCORE_THRESHOLD and not reasons,
                "reasons": reasons,
                "signals": {key: round(value, 4) for key, value in signals.items()},
            }
        )
    summary = _quality_summary(windows)
    return {"version": SHOT_QUALITY_VERSION, "windows": windows, "summary": summary}


def _quality_summary(windows: list[dict[str, Any]]) -> dict[str, Any]:
    if not windows:
        return {}
    rejected = [window for window in windows if not bool(window.get("eligible", True))]
    reasons: dict[str, int] = {}
    for window in rejected:
        for reason in window.get("reasons") or ["low director score"]:
            reasons[str(reason)] = reasons.get(str(reason), 0) + 1
    return {
        "windows": len(windows),
        "rejected_windows": len(rejected),
        "rejected_percent": round(len(rejected) / len(windows) * 100.0, 1),
        "reasons": reasons,
    }


def _face_like_score(rgb: np.ndarray) -> float:
    # Deterministic lightweight fallback: find a face-sized skin-tone region in the upper/middle frame.
    r = rgb[:, :, 0]
    g = rgb[:, :, 1]
    b = rgb[:, :, 2]
    mask = (r > 70) & (g > 45) & (b > 30) & (r > g * 1.05) & (r > b * 1.25) & ((np.maximum.reduce([r, g, b]) - np.minimum.reduce([r, g, b])) > 15)
    height, width = mask.shape
    roi = mask[: int(height * 0.72), int(width * 0.18) : int(width * 0.82)]
    area = float(np.mean(roi))
    if area <= 0:
        return 0.0
    yx = np.argwhere(roi)
    if yx.size == 0:
        return 0.0
    y_min, x_min = yx.min(axis=0)
    y_max, x_max = yx.max(axis=0)
    bbox_area = ((y_max - y_min + 1) * (x_max - x_min + 1)) / max(1, roi.shape[0] * roi.shape[1])
    return max(0.0, min(1.0, area * 8.0 + bbox_area * 0.8))


def _sharpness_score(gray: np.ndarray) -> float:
    gy, gx = np.gradient(gray)
    value = float(np.var(gx) + np.var(gy))
    return max(0.0, min(1.0, value / 1800.0))


def _exposure_score(gray: np.ndarray) -> float:
    mean = float(np.mean(gray))
    clipped = float(np.mean((gray < 8) | (gray > 247)))
    mean_score = 1.0 - min(1.0, abs(mean - 118.0) / 118.0)
    return max(0.0, min(1.0, mean_score * (1.0 - min(1.0, clipped * 3.0))))


def _source_role(source: dict[str, Any]) -> str:
    explicit = str(source.get("camera_role") or "").strip().lower()
    if explicit in {"360", "fixed_rear", "handheld"}:
        return explicit
    projection = str(source.get("projection") or "").lower()
    filename = str(source.get("filename") or source.get("path") or source.get("source_path") or "").lower()
    if projection in {"equirect", "raw_insv"} or filename.endswith(".insv") or "360" in filename:
        return "360"
    if "iphone" in filename or filename.endswith(".mov"):
        return "fixed_rear"
    return "handheld"

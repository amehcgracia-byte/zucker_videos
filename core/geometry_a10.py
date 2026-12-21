"""A10 geometric preflight for rendered Stage views, without image inference."""
from __future__ import annotations

import copy
import math
from typing import Any

VERSION = "a10-geometry-1"
DEFAULT_MARGIN = 0.01
MAX_AUTO_MOTION_ZOOM = 1.38
CONCERT_WIDE_FOV_DEG = 150.0
CONCERT_WIDE_PITCH_DEG = 35.0


def _finite(value: Any, default: float) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _base_rect(segment: dict[str, Any], source_width: int, source_height: int,
               output_aspect: float) -> tuple[float, float, float, float]:
    """Reproduce flat_framing, then the centred 16:9 export crop."""
    framing = segment.get("flat_framing") or {}
    zoom = max(1.0, _finite(framing.get("zoom"), 1.0))
    aspect = max(0.1, source_width / max(1, source_height))
    framed_w = framed_h = 1 / zoom
    cx = min(1.0, max(0.0, _finite(framing.get("x"), 0.5)))
    cy = min(1.0, max(0.0, _finite(framing.get("y"), 0.5)))
    framed_x = min(1.0 - framed_w, max(0.0, cx - framed_w / 2))
    framed_y = min(1.0 - framed_h, max(0.0, cy - framed_h / 2))
    width = min(framed_w, framed_h * output_aspect / aspect)
    height = min(framed_h, framed_w * aspect / output_aspect)
    left = framed_x + (framed_w - width) / 2
    top = framed_y + (framed_h - height) / 2
    return left, top, width, height


def _progress(motion: dict[str, Any], duration: float, t: float) -> float:
    total = max(.1, _finite(motion.get("continuity_duration_sec"), duration))
    offset = _finite(motion.get("continuity_offset_sec"), 0.0)
    factor = min(2.0, max(.25, _finite(motion.get("speed_factor"), 1.0)))
    frames = max(1, round(total * 30))
    value = min(1.0, ((t + offset) * 30 / max(1, frames - 1)) * factor)
    if motion.get("easing") == "accelerate":
        return value ** 1.8
    if motion.get("library_version"):
        return value * value * (3 - 2 * value)
    return value


def _motion_crop(motion: dict[str, Any], amount: float) -> tuple[float, float, float]:
    kind = str(motion.get("type") or "")
    if kind == "zoom_crop":
        return min(1.6, max(1.0, _finite(motion.get("zoom"), 1.0))), .5, .5
    if kind != "ken_burns":
        return 1.0, .5, .5
    z0 = min(MAX_AUTO_MOTION_ZOOM, max(1.0, _finite(motion.get("zoom_start"), 1.0)))
    z1 = min(MAX_AUTO_MOTION_ZOOM, max(1.0, _finite(motion.get("zoom_end"), 1.0)))
    zoom = z0 + (z1 - z0) * amount
    if motion.get("lock_target"):
        tx = min(.75, max(.25, _finite(motion.get("target_x"), .5)))
        ty = min(.65, max(.35, _finite(motion.get("target_y"), .5)))
        if zoom > 1.001:
            px = min(1.0, max(0.0, (zoom * tx - .5) / (zoom - 1)))
            py = min(1.0, max(0.0, (zoom * ty - .5) / (zoom - 1)))
        else:
            px = py = .5
    else:
        px = _finite(motion.get("pan_x_start", motion.get("pan_x", .5)), .5)
        px += (_finite(motion.get("pan_x_end", motion.get("pan_x", .5)), .5) - px) * amount
        py = _finite(motion.get("pan_y_start", motion.get("pan_y", .5)), .5)
        py += (_finite(motion.get("pan_y_end", motion.get("pan_y", .5)), .5) - py) * amount
    if motion.get("enforce_top_edge") is not False and not motion.get("centered"):
        py = max(py, .80 + .5 / zoom)
    return zoom, px, py


def _subject_box(subject_box: dict[str, Any] | None) -> tuple[float, float, float, float] | None:
    if not isinstance(subject_box, dict):
        return None
    try:
        box = tuple(float(subject_box[key]) for key in ("x1", "y1", "x2", "y2"))
    except (KeyError, TypeError, ValueError):
        return None
    return box if all(math.isfinite(value) for value in box) and 0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1 else None


def inspect_flat(segment: dict[str, Any], *, source_width: int = 1920,
                 source_height: int = 1080, output_aspect: float = 16 / 9,
                 margin: float = DEFAULT_MARGIN,
                 subject_box: dict[str, Any] | None = None) -> dict[str, Any]:
    """Check the source rectangle at every output frame of the movement."""
    margin = min(.10, max(0.0, _finite(margin, DEFAULT_MARGIN)))
    duration = max(.1, _finite(segment.get("duration_sec"), 1.0))
    base_x, base_y, base_w, base_h = _base_rect(segment, source_width, source_height, output_aspect)
    motion = segment.get("motion") or {}
    box = _subject_box(subject_box)
    use_box = box is not None and _finite(motion.get("subject_confidence"), 1.0) >= .5
    failures: set[str] = set()
    min_inset = 1.0
    max_total_zoom = 1.0
    frame_count = max(2, math.ceil(duration * 30))
    for frame in range(frame_count + 1):
        t = min(duration, frame / 30)
        z, px, py = _motion_crop(motion, _progress(motion, duration, t))
        max_total_zoom = max(max_total_zoom, z * _finite((segment.get("flat_framing") or {}).get("zoom"), 1.0))
        if not all(math.isfinite(value) for value in (z, px, py)) or not (0 <= px <= 1 and 0 <= py <= 1):
            failures.add("trajectory_out_of_bounds")
            continue
        local_w, local_h = 1 / z, 1 / z
        local_x, local_y = (1 - local_w) * px, (1 - local_h) * py
        x1, y1 = base_x + base_w * local_x, base_y + base_h * local_y
        x2, y2 = x1 + base_w * local_w, y1 + base_h * local_h
        inset = min(x1, y1, 1 - x2, 1 - y2)
        min_inset = min(min_inset, inset)
        if inset < -1e-6:
            failures.add("crop_outside_source")
        # A full-frame view is valid even though it has no optional margin.
        elif z > 1.001 and min(x1 - base_x, y1 - base_y,
                                base_x + base_w - x2, base_y + base_h - y2) < min(
                                    margin, .5 * (1 - 1 / z)) * min(base_w, base_h) - 1e-6:
            failures.add("insufficient_motion_margin")
        if use_box:
            bx1, by1, bx2, by2 = box
            if (bx1 < x1 + .045 * (x2 - x1) or bx2 > x2 - .045 * (x2 - x1)
                    or by1 < y1 + .075 * (y2 - y1) or by2 > y2 - .045 * (y2 - y1)):
                failures.add("verified_subject_cropped")
    if motion.get("type") == "ken_burns" and max(_finite(motion.get("zoom_start"), 1),
                                                _finite(motion.get("zoom_end"), 1)) > MAX_AUTO_MOTION_ZOOM + 1e-6:
        failures.add("excessive_motion_zoom")
    return {"version": VERSION, "safe": not failures, "failures": sorted(failures),
            "sampled_frames": frame_count + 1, "minimum_source_inset": round(min_inset, 6),
            "maximum_combined_zoom": round(max_total_zoom, 6),
            "subject_evidence": "verified_box" if use_box else "unavailable",
            "stabilization_edge": "mirror" if segment.get("stabilization") is True else "none"}


def repair_auto_flat(segment: dict[str, Any], *, source_width: int = 1920,
                     source_height: int = 1080, margin: float = DEFAULT_MARGIN,
                     subject_box: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Reduce auto motion amplitude, then reject motion if no safe path exists."""
    original = copy.deepcopy(segment)
    inspect_args = {"source_width": source_width, "source_height": source_height,
                    "margin": margin, "subject_box": subject_box}
    first = inspect_flat(original, **inspect_args)
    if first["safe"] or original.get("manual_view") or (original.get("motion") or {}).get("type") != "ken_burns":
        return original, {**first, "action": "none" if first["safe"] else "manual_or_unhandled"}
    motion = original["motion"]
    for factor in (.75, .5, .25):
        candidate = copy.deepcopy(original)
        fixed = candidate["motion"]
        for key in ("zoom_start", "zoom_end"):
            fixed[key] = min(MAX_AUTO_MOTION_ZOOM, 1 + (_finite(motion.get(key), 1) - 1) * factor)
        for key in ("pan_x_start", "pan_x_end", "pan_y_start", "pan_y_end", "target_x", "target_y"):
            if key in fixed:
                fixed[key] = .5 + (_finite(motion[key], .5) - .5) * factor
        checked = inspect_flat(candidate, **inspect_args)
        if checked["safe"]:
            return candidate, {**checked, "action": "reduced_amplitude", "factor": factor,
                               "initial_failures": first["failures"]}
    # Reject the unsafe automatic move; retain its source and shot timing.
    candidate = copy.deepcopy(original)
    candidate["motion"] = {"type": "ken_burns", "movement": "full_static", "zoom_start": 1.0,
                           "zoom_end": 1.0, "pan_x_start": .5, "pan_x_end": .5,
                           "pan_y_start": .5, "pan_y_end": .5, "enforce_top_edge": False}
    candidate["motion_enabled"] = False
    checked = inspect_flat(candidate, **inspect_args)
    return candidate, {**checked, "action": "rejected_motion", "initial_failures": first["failures"]}


def inspect_spherical(segment: dict[str, Any], *, fps: int = 30) -> dict[str, Any]:
    """Sample the exact export pose curve; full equirect has no spatial edge."""
    from core.spherical_view import view_parameters
    from core.stages.export import _v360_motion_at
    shot = segment.get("spherical_shot") or {}
    if not shot:
        return {"version": VERSION, "safe": True, "sampled_frames": 0, "coverage": "not_spherical"}
    duration = max(.1, _finite(segment.get("duration_sec"), 1.0))
    count = max(2, math.ceil(duration * fps))
    failures = set()
    min_fov, max_fov = float("inf"), 0.0
    for index in range(count + 1):
        yaw, pitch, fov = _v360_motion_at(shot, duration, min(duration, index / fps))
        if not all(math.isfinite(value) for value in (yaw, pitch, fov)):
            failures.add("nonfinite_pose")
            continue
        view = view_parameters(yaw, pitch, fov, 16 / 9, str(shot.get("type") or ""),
                               projection_preset=shot.get("projection_preset"),
                               roll=_finite(shot.get("roll"), 0.0))
        min_fov = min(min_fov, float(view["h_fov"]))
        max_fov = max(max_fov, float(view["h_fov"]))
        if view["projection"] not in {"flat", "sg"}:
            failures.add("invalid_projection")
    projection = str(segment.get("projection") or "").lower()
    coverage = "full_sphere" if projection == "equirect" else "lens_mask_unverified" if projection == "raw_insv" else "unknown"
    return {"version": VERSION, "safe": not failures, "failures": sorted(failures),
            "sampled_frames": count + 1, "coverage": coverage,
            "min_fov": round(min_fov, 4) if math.isfinite(min_fov) else None,
            "max_fov": round(max_fov, 4)}


def concert_perspective_risk(shot: dict[str, Any], *, wide_fov: float = CONCERT_WIDE_FOV_DEG,
                             wide_pitch: float = CONCERT_WIDE_PITCH_DEG) -> bool:
    """Flag the demonstrated steep, ultrawide automatic concert composition.

    This is a view-selection warning, not a claim that the authored pose is
    geometrically invalid. Ordinary wide stage views and narrow close-ups are
    not rejected by pitch alone.
    """
    if not shot or shot.get("type") in {"recorded_move", "planet"}:
        return False
    from core.spherical_view import effective_fov
    fov = effective_fov(_finite(shot.get("fov"), 95.0), str(shot.get("type") or ""),
                        shot.get("projection_preset"))
    return bool(fov > wide_fov and abs(_finite(shot.get("pitch"), 0.0)) > wide_pitch)


def soften_auto_concert_pose(chosen: dict[str, Any] | None, *,
                             musical_subject: str = "") -> tuple[dict[str, Any] | None, str]:
    """Reduce only a demonstrated high-risk automatic view, never its landmark."""
    if not chosen or not concert_perspective_risk(chosen):
        return chosen, "none"
    if musical_subject and str(chosen.get("subject") or chosen.get("type") or "") == musical_subject:
        return chosen, "musical_evidence"
    adjusted = dict(chosen)
    adjusted["fov"] = min(_finite(chosen.get("fov"), 140.0), 140.0)
    adjusted["pitch"] = max(-30.0, min(30.0, _finite(chosen.get("pitch"), 0.0)))
    return adjusted, "reduced_automatic_perspective"

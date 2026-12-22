"""Conservative, optional stage context from already sampled person evidence.

Geometry is supplied with an independently checked calibration. A stage zone is
an observation at a time, never a permanent identity or an instrument claim.
This module does not affect Stage scoring or request new video detections.
"""
from __future__ import annotations

import math
import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Any

from core.musician_evidence_a10 import _key_lock
from core.normalization import global_cache_root
from core.project import atomic_write_json
from core.stages.base import stable_fingerprint
import json

VERSION = "a10-stage-map-1"
MIN_DETECTOR_CONFIDENCE = .65
MAX_X_ERROR = .13  # fraction of the 640-pixel reference view
MIN_UNIQUE_MARGIN = .075


def project_x(box: list[float], homography: list[list[float]]) -> float | None:
    """Project the horizontal centre; reject singular or implausible maps."""
    if len(box) != 4 or len(homography) != 3 or any(len(row) != 3 for row in homography):
        return None
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    h = homography
    denominator = h[2][0] * x + h[2][1] * y + h[2][2]
    if not math.isfinite(denominator) or abs(denominator) < 1e-8:
        return None
    result = (h[0][0] * x + h[0][1] * y + h[0][2]) / denominator
    return result if math.isfinite(result) and -.1 <= result <= 1.1 else None


def stage_zone(x: float | None) -> str:
    """Descriptive zone in this calibrated reference view, not a fixed seat."""
    if x is None or not 0 <= x <= 1:
        return "unknown"
    return "left" if x < 1 / 3 else "right" if x >= 2 / 3 else "center"


def load_or_compute_context(inputs: dict[str, Any], compute,
                            *, cache_root: Path | None = None, project=None) -> tuple[dict[str, Any], bool]:
    """Reuse the existing versioned, locked global media-cache namespace."""
    digest = stable_fingerprint({"stage_map": VERSION, "inputs": inputs})[:32]
    path = (cache_root or global_cache_root()) / "musician_evidence" / f"stage-map-{digest}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _key_lock(path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") == VERSION and data.get("input_fingerprint") == digest:
                if project is not None:
                    reference = project.data.get("settings", {}).get("analysis", {}).get("a10_stage_map") or {}
                    if reference.get("path") == str(path.resolve(strict=True)) and reference.get("sha256") != hashlib.sha256(path.read_bytes()).hexdigest():
                        raise ValueError("identity profile hash changed")
                    _record_profile_reference(project, path, digest)
                return data, True
        except (OSError, ValueError, AttributeError):
            pass
        data = compute()
        if data.get("version") != VERSION or data.get("validated_for_stage") is not False:
            raise ValueError("unvalidated stage context required")
        data["input_fingerprint"] = digest
        atomic_write_json(path, data)
        if project is not None:
            _record_profile_reference(project, path, digest)
        return data, False


def _record_profile_reference(project, path: Path, fingerprint: str) -> None:
    """Reference a small versioned cache profile in existing project metadata.

    The Owner checkpoint only archives this whitelisted cache type; hydrate
    follows project references. Do not rewrite a project on a cache hit.
    """
    receipt = {"version": VERSION, "input_fingerprint": fingerprint,
               "path": str(path.resolve(strict=True)),
               "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    analysis = project.data.setdefault("settings", {}).setdefault("analysis", {})
    if analysis.get("a10_stage_map") != receipt:
        analysis["a10_stage_map"] = receipt
        project.save()


def detection_reason(*, first_frame: bool = False, unknown_person: bool = False,
                     composition_changed: bool = False, track_lost: bool = False,
                     evidence_conflict: bool = False, confidence: float = 1.0,
                     seconds_since_detection: float = 0.0) -> str | None:
    """Bounded adaptive-sampling policy; a None result reuses existing evidence."""
    if first_frame:
        return "first_frame"
    if unknown_person:
        return "unknown_person"
    if composition_changed:
        return "composition_changed"
    if track_lost:
        return "track_lost"
    if evidence_conflict:
        return "evidence_conflict"
    if not math.isfinite(confidence) or confidence < .65:
        return "low_confidence"
    if seconds_since_detection >= 2.0:
        return "refresh_interval"
    return None


def contextual_links(observations: list[dict[str, Any]],
                     calibrations: dict[float, dict[str, Any]],
                     *, source_camera: str, reference_camera: str) -> dict[str, Any]:
    """Link local tracks only after two unique, synchronized observations.

    A homography calibrated on background is approximate for people at other
    depths. Horizontal position is therefore a candidate filter, not identity
    proof. The caller must supply local track anchors and calibration quality.
    """
    by_frame: dict[tuple[float, str], list[dict[str, Any]]] = defaultdict(list)
    mapped = []
    for row in observations:
        by_frame[(float(row["time_sec"]), str(row["camera_id"]))].append(row)
        mapped.append({"observation_id": row["observation_id"], "time_sec": row["time_sec"],
                       "camera_id": row["camera_id"], "box": row["box"],
                       "local_anchor": row.get("local_anchor"), "zone": "unknown",
                       "stage_x": None, "confidence": row.get("confidence", 0),
                       "instrument": None})
    by_id = {row["observation_id"]: row for row in mapped}
    supports: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    rejected = []
    for time_sec, calibration in sorted(calibrations.items()):
        source = by_frame.get((float(time_sec), source_camera), [])
        reference = by_frame.get((float(time_sec), reference_camera), [])
        if not calibration.get("validated") or int(calibration.get("inliers", 0)) < 15:
            rejected.append({"time_sec": time_sec, "reason": "uncalibrated"})
            continue
        homography = calibration["homography"]
        for row in reference:
            x = (row["box"][0] + row["box"][2]) / 2
            by_id[row["observation_id"]]["stage_x"] = round(x, 5)
            by_id[row["observation_id"]]["zone"] = stage_zone(x)
        for row in source:
            x = project_x(row["box"], homography)
            if x is not None:
                by_id[row["observation_id"]]["stage_x"] = round(x, 5)
                by_id[row["observation_id"]]["zone"] = stage_zone(x)
            if x is None or not row.get("local_anchor") or float(row.get("confidence", 0)) < MIN_DETECTOR_CONFIDENCE:
                continue
            ranked = sorted(((abs(x - (other["box"][0] + other["box"][2]) / 2), other)
                             for other in reference if other.get("local_anchor")
                             and float(other.get("confidence", 0)) >= MIN_DETECTOR_CONFIDENCE),
                            key=lambda item: (item[0], item[1]["observation_id"]))
            if not ranked:
                continue
            distance, other = ranked[0]
            if distance > MAX_X_ERROR or (len(ranked) > 1 and ranked[1][0] - distance < MIN_UNIQUE_MARGIN):
                rejected.append({"time_sec": time_sec, "observation_id": row["observation_id"],
                                 "reason": "ambiguous_position"})
                continue
            supports[(str(row["local_anchor"]), str(other["local_anchor"]))].append(
                {"time_sec": time_sec, "source_observation": row["observation_id"],
                 "reference_observation": other["observation_id"],
                 "x_error": round(distance, 5),
                 "confidence": round(min(float(row["confidence"]), float(other["confidence"]))
                                     * max(0.0, 1 - distance / MAX_X_ERROR), 4)})
    # A repeated match can still be a coincidence. Reject conflicting anchors
    # and keep the result as provisional metadata, never Stage validation.
    candidates = [(key, rows) for key, rows in supports.items()
                  if len({row["time_sec"] for row in rows}) >= 2]
    left_count = {key[0]: sum(other[0][0] == key[0] for other in candidates) for key, _ in candidates}
    right_count = {key[1]: sum(other[0][1] == key[1] for other in candidates) for key, _ in candidates}
    links = [{"source_anchor": key[0], "reference_anchor": key[1],
              "support": rows, "confidence": round(min(row["confidence"] for row in rows), 4),
              "status": "provisional_context", "selection_used": False}
             for key, rows in candidates if left_count[key[0]] == 1 and right_count[key[1]] == 1]
    return {"version": VERSION, "reference_camera": reference_camera,
            "cameras": sorted(set(row["camera_id"] for row in observations)),
            "observations": mapped, "cross_camera_links": links,
            "rejections": rejected, "validated_for_stage": False}


def with_manual_candidates(context: dict[str, Any], profile: dict[str, Any],
                           camera_sources: dict[str, str]) -> dict[str, Any]:
    """Annotate cached context without re-running detection or changing confidence.

    Camera labels are a candidate set. A view label only narrows that set
    when a sampled observation explicitly names the view slot. No labels are
    interpreted as evidence that a musician is playing.
    """
    from core.camera_musicians_a10 import manual_candidates
    result = {**context, "observations": []}
    for row in context.get("observations", []):
        source = camera_sources.get(str(row.get("camera_id")), "")
        hint = manual_candidates(profile, source, slot=row.get("view_slot"))
        result["observations"].append({**row, "manual_candidates": hint})
    result["cross_camera_links"] = list(context.get("cross_camera_links", []))
    result["validated_for_stage"] = False
    return result

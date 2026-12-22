"""Conservative, reusable performer evidence for Stage and Push.

No face recognition or instrument inference. The input is existing person-box
observations; uncertain associations stay unknown. This is part of the app's
existing global media cache, rather than a second storage system.
"""
from __future__ import annotations

import json
import math
import fcntl
import re
from contextlib import contextmanager
from itertools import groupby
from pathlib import Path
from typing import Any, Callable

from core.normalization import cache_key_for_source, global_cache_root
from core.project import atomic_write_json
from core.stages.base import stable_fingerprint

VERSION = "a10-musician-evidence-4"
MAX_GAP_SEC = 2.0
MAX_CENTER_DISTANCE = 0.12


@contextmanager
def _key_lock(path: Path):
    """Use the same advisory flock mechanism as project pipeline locks."""
    with path.with_suffix(".lock").open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _center(box: list[float]) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _distance(a: list[float], b: list[float]) -> float:
    ax, ay = _center(a)
    bx, by = _center(b)
    return math.hypot(ax - bx, ay - by)


def _iou(a: list[float], b: list[float]) -> float:
    width = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    intersection = width * height
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return intersection / max(1e-9, area_a + area_b - intersection)


def track(observations: list[dict[str, Any]], camera_id: str,
          *, max_gap_sec: float = MAX_GAP_SEC) -> dict[str, Any]:
    """Associate boxes within one camera, with mutual uniqueness and ambiguity guards."""
    ordered = sorted(observations, key=lambda row: (float(row["time_sec"]), str(row.get("observation_id", ""))))
    tracks: dict[str, dict[str, Any]] = {}
    result = []
    serial = 0
    for time_sec, group in groupby(ordered, key=lambda row: float(row["time_sec"])):
        frame = list(group)
        proposals = []
        for index, row in enumerate(frame):
            box = [float(x) for x in row["box"]]
            if len(box) != 4 or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
                raise ValueError("invalid normalized person box")
            choices = sorted(((_distance(box, state["box"]), key) for key, state in tracks.items()
                              if 0 < time_sec - state["time_sec"] <= max_gap_sec
                              and _iou(box, state["box"]) >= 0.20), key=lambda item: (item[0], item[1]))
            if choices and choices[0][0] <= MAX_CENTER_DISTANCE:
                # Two equally plausible tracks cannot be resolved from position alone.
                if len(choices) > 1 and choices[1][0] - choices[0][0] < 0.035:
                    proposals.append((index, None, 0.0, "ambiguous"))
                else:
                    proposals.append((index, choices[0][1], choices[0][0], "matched"))
            else:
                # A temporary loss cannot prove a new person. Leave it unknown.
                old_nearby = any(time_sec - state["time_sec"] > max_gap_sec
                                 and _distance(box, state["box"]) <= MAX_CENTER_DISTANCE
                                 and _iou(box, state["box"]) >= 0.20 for state in tracks.values())
                proposals.append((index, None, 0.0, "unresolved_after_gap" if old_nearby else "new"))
        counts = {key: sum(proposal[1] == key for proposal in proposals) for key in tracks}
        for index, key, distance, status in proposals:
            row = frame[index]
            box = [float(x) for x in row["box"]]
            confidence = max(0.0, min(1.0, float(row.get("confidence", 0.0))))
            association_confidence = 0.0
            if key and counts[key] > 1:
                key, status = None, "ambiguous"
            if status == "new" and confidence >= 0.70:
                serial += 1
                key = f"{camera_id}:person-{serial:03d}"
                status = "new_unconfirmed"
            if key:
                old = tracks.get(key)
                if status == "matched" and old is not None:
                    overlap = _iou(box, old["box"])
                    association_confidence = min(confidence, old["detector_confidence"]) * (.5 + .5 * overlap)
                else:
                    association_confidence = 0.0
                tracks[key] = {"box": box, "time_sec": time_sec,
                               "detector_confidence": confidence,
                               "observations": (old or {}).get("observations", 0) + 1}
                # A single detection is not a stable identity.
                if tracks[key]["observations"] < 2:
                    status = "new_unconfirmed"
            result.append({"observation_id": str(row.get("observation_id", f"{time_sec}:{index}")),
                           "time_sec": time_sec, "box": list(row["box"]),
                           "identity_id": key if status == "matched" else None,
                           "identity_confidence": round(association_confidence, 4)
                           if status == "matched" else 0.0,
                           "association": status, "camera_id": camera_id})
    return {"schema": 1, "version": VERSION, "camera_id": camera_id,
            "observations": result, "cross_camera_links": [],
            "validated_for_stage": False,
            "instrument_evidence": [], "musical_activity_evidence": []}


def cache_path(source_path: str | Path, camera_id: str, model_version: str,
               parameters: dict[str, Any], *, content_id: str | None = None,
               cache_root: Path | None = None) -> Path:
    # A supplied content digest permits reuse after an authorized media move.
    # The existing source key is the safe fallback when no digest is available.
    if content_id is not None and re.fullmatch(r"[a-f0-9]{64}", content_id) is None:
        raise ValueError("content_id must be a SHA-256 hex digest")
    source = str(content_id or cache_key_for_source(source_path))
    key = stable_fingerprint({"source": source, "camera": camera_id,
                              "model": model_version, "parameters": parameters,
                              "schema": VERSION})[:32]
    return (cache_root or global_cache_root()) / "musician_evidence" / f"{key}.json"


def load_or_compute(source_path: str | Path, camera_id: str, model_version: str,
                    parameters: dict[str, Any], compute: Callable[[], list[dict[str, Any]]],
                    *, content_id: str | None = None,
                    cache_root: Path | None = None) -> tuple[dict[str, Any], bool]:
    """Cache raw-source evidence across projects and Stage/Push; one producer per key."""
    path = cache_path(source_path, camera_id, model_version, parameters,
                      content_id=content_id, cache_root=cache_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The same advisory lock primitive already guards project pipelines.
    with _key_lock(path):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("version") == VERSION and payload.get("model_version") == model_version:
                return payload, True
        except (OSError, ValueError, AttributeError):
            pass
        payload = track(compute(), camera_id, max_gap_sec=float(parameters.get("max_gap_sec", MAX_GAP_SEC)))
        payload["model_version"] = model_version
        payload["parameters"] = parameters
        atomic_write_json(path, payload)
        return payload, False


def identity_for_window(profile: dict[str, Any], start_sec: float, end_sec: float) -> dict[str, Any]:
    """Return a dominant *verified* identity only when evidence is unambiguous."""
    rows = [row for row in profile.get("observations", [])
            if start_sec <= float(row.get("time_sec", -1)) < end_sec
            and row.get("identity_id") and float(row.get("identity_confidence", 0)) >= 0.65]
    by_id: dict[str, list[float]] = {}
    for row in rows:
        by_id.setdefault(str(row["identity_id"]), []).append(float(row["identity_confidence"]))
    if not by_id:
        return {"identity_id": None, "confidence": 0.0, "reason": "unknown"}
    ranked = sorted(by_id.items(), key=lambda item: (-len(item[1]), item[0]))
    if len(ranked) > 1 and len(ranked[0][1]) < 2 * len(ranked[1][1]):
        return {"identity_id": None, "confidence": 0.0, "reason": "multiple_people"}
    return {"identity_id": ranked[0][0],
            "confidence": round(sum(ranked[0][1]) / len(ranked[0][1]), 4),
            "reason": "tracked_person"}


def stage_identity_for_window(profile: dict[str, Any], start_sec: float, end_sec: float) -> dict[str, Any]:
    """Keep Stage scoring off until a profile has independent validation."""
    if profile.get("version") != VERSION or profile.get("validated_for_stage") is not True:
        return {"identity_id": None, "confidence": 0.0, "reason": "profile_unvalidated"}
    return identity_for_window(profile, start_sec, end_sec)


def push_identity_for_window(profile: dict[str, Any], start_sec: float, end_sec: float) -> dict[str, Any]:
    """Expose the same cached evidence to Push as provisional metadata only."""
    if profile.get("version") != VERSION:
        return {"identity_id": None, "confidence": 0.0, "reason": "stale_profile",
                "selection_used": False}
    return {**identity_for_window(profile, start_sec, end_sec), "selection_used": False}


def instrument_event(*, instrument: str, visible_confidence: float,
                     identity_id: str | None = None, association_confidence: float = 0.0,
                     playing_visual_confidence: float = 0.0,
                     audio_support: bool = False) -> dict[str, Any]:
    """Keep visibility, person association and active playing as separate claims."""
    allowed = {"voice", "microphone", "guitar", "bass", "keyboard", "drums",
               "percussion", "drum_machine", "saxophone", "trumpet", "flute", "other", "unknown"}
    if instrument not in allowed:
        raise ValueError("unsupported instrument category")
    for confidence in (visible_confidence, association_confidence, playing_visual_confidence):
        if not 0 <= confidence <= 1:
            raise ValueError("confidence must be between zero and one")
    associated = identity_id if visible_confidence >= .65 and association_confidence >= .75 else None
    return {"instrument": instrument, "visible_confidence": round(visible_confidence, 4),
            "identity_id": associated, "association_confidence": round(association_confidence, 4) if associated else 0.0,
            "playing_visual_confidence": round(playing_visual_confidence, 4),
            "active_playing_supported": bool(associated and playing_visual_confidence >= .75 and audio_support),
            "audio_support": bool(audio_support), "solo_supported": False}


def screen_time(segments: list[dict[str, Any]]) -> dict[str, Any]:
    """Track contiguous appearances and keep unidentified screen time explicit."""
    totals: dict[str, dict[str, float | int]] = {}
    previous_key = None
    previous_end = None
    ordered = sorted(segments, key=lambda row: float(row["start_sec"]))
    for segment in ordered:
        identity = segment.get("identity_id") if float(segment.get("identity_confidence") or 0) >= 0.65 else None
        key = str(identity or "unknown")
        start = float(segment["start_sec"])
        duration = float(segment["duration_sec"])
        record = totals.setdefault(key, {"seconds": 0.0, "appearances": 0, "last_end_sec": 0.0})
        record["seconds"] = round(float(record["seconds"]) + duration, 6)
        if key != previous_key or previous_end is None or abs(start - previous_end) > 0.04:
            record["appearances"] = int(record["appearances"]) + 1
        previous_end = start + duration
        record["last_end_sec"] = round(previous_end, 6)
        previous_key = key
    for record in totals.values():
        record["mean_appearance_sec"] = round(float(record["seconds"]) / max(1, int(record["appearances"])), 6)
        record["seconds_since_last_appearance"] = round(max(0.0, (previous_end or 0.0) - float(record["last_end_sec"])), 6)
    identified = {key: row for key, row in totals.items() if key != "unknown"}
    known_seconds = sum(float(row["seconds"]) for row in identified.values())
    concentration = sum((float(row["seconds"]) / known_seconds) ** 2 for row in identified.values()) if known_seconds else None
    return {"per_identity": totals, "identified_people": len(identified),
            "known_screen_seconds": round(known_seconds, 6),
            "unknown_screen_seconds": float(totals.get("unknown", {}).get("seconds", 0.0)),
            "concentration_hhi": round(concentration, 6) if concentration is not None else None}

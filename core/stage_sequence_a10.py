"""A10 Stage source ranking and reproducible, render-free decision evidence.

This module only consumes analysis already attached to candidates. Missing
visual or musical evidence is represented as unknown, never guessed.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

VERSION = "a10-stage-block04b-1"
DEFAULTS = {
    "quality_weight": 1.0,
    "quota_weight": 0.32,
    "camera_change_cost": 0.055,
    "recent_composition_penalty": 0.22,
    "source_repeat_penalty": 0.06,
    "history_shots": 8,
    "similarity_threshold": 0.88,
    "similarity_gap_sec": 45.0,
    "lookahead_weight": 0.35,
    "identity_repeat_penalty": 0.10,
    "identity_dominance_penalty": 0.05,
    "identity_continuity_bonus": 0.025,
}


def source_key(source: dict[str, Any]) -> str:
    """Stable opaque key; private paths never enter decision traces."""
    identity = str(source.get("source_id") or source.get("source_path") or source.get("path") or source.get("camera_id") or "")
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def _public(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _public(item) for key, item in value.items()
                if not any(word in str(key).lower() for word in ("path", "token", "secret", "password", "url"))}
    if isinstance(value, list):
        return [_public(item) for item in value]
    if isinstance(value, str) and (value.startswith("/") or value.startswith("file:") or "://" in value):
        return "[redacted]"
    return value


def configuration(settings: dict[str, Any] | None) -> dict[str, Any]:
    raw = (settings or {}).get("a10_stage") or {}
    config = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        if key in raw:
            try:
                value = type(default)(raw[key])
                if not math.isfinite(float(value)) or value < 0:
                    continue
                config[key] = value
            except (TypeError, ValueError, OverflowError):
                pass
    config["history_shots"] = min(32, max(1, int(config["history_shots"])))
    config["similarity_threshold"] = min(1.0, float(config["similarity_threshold"]))
    return config


def _numeric(value: Any, fallback: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else fallback
    except (TypeError, ValueError):
        return fallback


def _composition(candidate: dict[str, Any]) -> dict[str, Any]:
    raw = candidate.get("composition") or {}
    return {
        "visual_hash": str(raw.get("visual_hash") or ""),
        "scale": _numeric(raw.get("scale"), 0.0),
        "x": _numeric(raw.get("x"), -1.0),
        "y": _numeric(raw.get("y"), -1.0),
        "subject_id": str(raw.get("subject_id") or ""),
        "view": str(raw.get("view") or ""),
    }


def _hash_similarity(left: str, right: str) -> float | None:
    if not left or not right or len(left) != len(right):
        return None
    try:
        a, b = int(left, 16), int(right, 16)
        return 1.0 - (a ^ b).bit_count() / (len(left) * 4)
    except ValueError:
        return None


def composition_similarity(left: dict[str, Any], right: dict[str, Any]) -> float:
    left_raw = left.get("composition") or {}
    right_raw = right.get("composition") or {}
    visual = _hash_similarity(str(left_raw.get("visual_hash") or ""),
                              str(right_raw.get("visual_hash") or ""))
    if visual is not None:
        return visual
    if left.get("camera_type") != right.get("camera_type"):
        return 0.0
    a, b = _composition(left), _composition(right)
    if a["subject_id"] and b["subject_id"] and a["subject_id"] != b["subject_id"]:
        return 0.0
    if a["view"] and b["view"] and a["view"] != b["view"]:
        return 0.0
    if a["x"] >= 0 and b["x"] >= 0:
        dx = abs(a["x"] - b["x"])
        if left.get("camera_type") == "360":
            dx = min(dx, 1.0 - dx)
        distance = math.hypot(dx, a["y"] - b["y"])
        scale = abs(a["scale"] - b["scale"])
        return max(0.0, 1.0 - distance * 2.5 - scale * 0.4)
    # Same source alone does not prove the composition is the same.
    return 0.0


def score_candidate(candidate: dict[str, Any], history: list[dict[str, Any]],
                    chosen_seconds: dict[str, float], targets: dict[str, float],
                    elapsed_sec: float, duration_sec: float, config: dict[str, Any]) -> dict[str, Any]:
    camera = str(candidate["camera_id"])
    quality = _numeric(candidate.get("quality"), 0.6)
    components = {"quality": round(config["quality_weight"] * quality, 6)}
    total_so_far = sum(chosen_seconds.values())
    actual = chosen_seconds.get(camera, 0.0) / total_so_far if total_so_far else 0.0
    target = _numeric(targets.get(camera), 1.0 / max(1, len(targets)))
    components["quota"] = round(config["quota_weight"] * (target - actual), 6)
    components["camera_change"] = round(-config["camera_change_cost"] if history and history[-1]["camera_id"] != camera else 0.0, 6)
    components["source_repeat"] = round(-config["source_repeat_penalty"] *
                                        sum(row.get("source_id") == candidate.get("source_id")
                                            for row in history[-config["history_shots"]:]) / 2.0, 6)
    closest = 0.0
    closest_gap = None
    for prior in history[-config["history_shots"]:]:
        similarity = composition_similarity(candidate, prior)
        if similarity > closest:
            closest = similarity
            closest_gap = max(0.0, elapsed_sec - _numeric(prior.get("target_start_sec")))
    justified = bool(candidate.get("musical_reason_evidence") or candidate.get("narrative_reason_evidence"))
    if closest >= config["similarity_threshold"] and not justified:
        decay = math.exp(-max(0.0, closest_gap or 0.0) / max(0.1, config["similarity_gap_sec"]))
        components["composition"] = round(-config["recent_composition_penalty"] * closest * decay, 6)
    else:
        components["composition"] = 0.0
    components["continuation"] = round(0.035 if history and history[-1].get("source_id") == candidate.get("source_id") and candidate.get("movement_continues") else 0.0, 6)
    identity = candidate.get("identity_id")
    confidence = _numeric(candidate.get("identity_confidence"))
    components["identity_repeat"] = 0.0
    components["identity_dominance"] = 0.0
    if confidence >= 0.65 and identity and not justified:
        recent_same = [row for row in history[-config["history_shots"]:]
                       if row.get("identity_id") == identity
                       and _numeric(row.get("identity_confidence")) >= 0.65]
        if recent_same:
            components["identity_repeat"] = round(-config["identity_repeat_penalty"] * confidence *
                                                   len(recent_same) / config["history_shots"], 6)
        verified = [row for row in history if row.get("identity_id")
                    and _numeric(row.get("identity_confidence")) >= 0.65]
        distinct = {str(row["identity_id"]) for row in verified}
        if len(distinct) >= 2:
            known_seconds = sum(max(0.0, _numeric(row.get("source_end_sec")) -
                                        _numeric(row.get("source_start_sec"))) for row in verified)
            same_seconds = sum(max(0.0, _numeric(row.get("source_end_sec")) -
                                       _numeric(row.get("source_start_sec")))
                               for row in verified if row["identity_id"] == identity)
            share = same_seconds / known_seconds if known_seconds >= 12.0 else 0.0
            components["identity_dominance"] = round(-config["identity_dominance_penalty"] * confidence *
                                                    max(0.0, min(1.0, (share - 0.60) / 0.40)), 6)
    continues_action = bool(candidate.get("visual_action_continues"))
    components["identity_continuity"] = round(config["identity_continuity_bonus"] * confidence
                                               if confidence >= 0.65 and continues_action
                                               and history and history[-1].get("identity_id") == identity
                                               else 0.0, 6)
    return {"components": components, "score": round(sum(components.values()), 6),
            "similarity": round(closest, 6), "similarity_gap_sec": closest_gap,
            "reason": "evidenced_repeat" if justified and closest >= config["similarity_threshold"] else "ranked_quality_continuity"}


def choose(candidates: list[dict[str, Any]], history: list[dict[str, Any]],
           chosen_seconds: dict[str, float], targets: dict[str, float],
           start_sec: float, duration_sec: float, config: dict[str, Any],
           next_candidates: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not candidates:
        raise ValueError("no candidates")
    rows = []
    for candidate in candidates:
        current = score_candidate(candidate, history, chosen_seconds, targets, start_sec, duration_sec, config)
        lookahead = 0.0
        if next_candidates:
            next_seconds = dict(chosen_seconds)
            next_seconds[str(candidate["camera_id"])] = next_seconds.get(str(candidate["camera_id"]), 0.0) + duration_sec
            future = [score_candidate(other, [*history, {**candidate, "target_start_sec": start_sec}], next_seconds, targets,
                                      start_sec + duration_sec, duration_sec, config)["score"]
                      for other in next_candidates]
            lookahead = config["lookahead_weight"] * max(future)
        rows.append({"candidate": candidate, **current, "lookahead": round(lookahead, 6),
                     "sequence_score": round(current["score"] + lookahead, 6)})
    rows.sort(key=lambda row: (-row["sequence_score"], -row["score"], str(row["candidate"]["source_id"])))
    return rows[0]["candidate"], rows


def trace_record(shot_id: str, sequence_id: str, target_start: float, target_end: float,
                 rows: list[dict[str, Any]], chosen: dict[str, Any],
                 source_start: float, source_end: float, movement: dict[str, Any],
                 config: dict[str, Any]) -> dict[str, Any]:
    selected = str(chosen["source_id"])
    ranked_first = str(rows[0]["candidate"]["source_id"])
    return {"schema": 1, "director_version": VERSION, "configuration": config,
            "shot_id": shot_id, "sequence_id": sequence_id,
            "target_interval_sec": [round(target_start, 6), round(target_end, 6)],
            "source": {"id": selected, "camera_id": chosen["camera_id"],
                       "camera_type": chosen["camera_type"],
                       "interval_sec": [round(source_start, 6), round(source_end, 6)]},
            "candidates": [{"source_id": row["candidate"]["source_id"],
                            "camera_id": row["candidate"]["camera_id"],
                            "camera_type": row["candidate"]["camera_type"],
                            "source_interval_sec": [round(float(row["candidate"].get("source_start_sec") or 0.0), 6),
                                                    round(float(row["candidate"].get("source_end_sec") or 0.0), 6)],
                            "score": row["score"], "components": row["components"],
                            "sequence_score": row["sequence_score"],
                            "similarity": row["similarity"],
                            "identity_id": row["candidate"].get("identity_id"),
                            "identity_confidence": row["candidate"].get("identity_confidence", 0.0),
                            "identity_reason": row["candidate"].get("identity_reason", "unknown"),
                            "reason": ("selected" if row["candidate"]["source_id"] == selected
                                       else "overridden_by_authored_preference" if row["candidate"]["source_id"] == ranked_first
                                       else "lower_sequence_score")}
                           for row in rows],
            "selection_reason": ("authored_spherical_preference" if selected != ranked_first else
                                 next(row["reason"] for row in rows if row["candidate"]["source_id"] == selected)),
            "movement": _public(movement)}


def trace_digest(records: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

"""Read-only A10 Stage replay from an existing A09 plan and registered project.

This is a bounded comparison, not a replacement for the original cut/beat
analysis. It recovers source sync offsets and authored spherical landmarks from
the A09 plan because the current project settings no longer carry the latter.
"""
from __future__ import annotations

import argparse
import copy
import json
import time
from pathlib import Path

from core.stages.edit import _youtube_multicam_plan


def replay(project_path: Path, a09_path: Path, policy: str = "a10",
           evidence_by_source: dict[str, dict] | None = None) -> tuple[dict, dict]:
    project = json.loads(project_path.read_text())
    a09 = json.loads(a09_path.read_text())
    original = a09["segments"]
    first = float(original[0]["master_start_sec"])
    last = float(original[-1]["master_start_sec"] + original[-1]["duration_sec"])
    by_path = {}
    for row in original:
        by_path.setdefault(str(row["source_path"]), row)
    sources = []
    for item in project["inputs"]["videos"]:
        path = str(item["path"])
        if path not in by_path:
            continue
        row = by_path[path]
        probe = item.get("probe") or {}
        sources.append({**item, **({"musician_evidence": evidence_by_source[path]}
                                  if evidence_by_source and path in evidence_by_source else {}),
                        "source_path": path, "filename": Path(path).name,
                        "offset_sec": float(row["master_start_sec"] - row["clip_start_sec"]),
                        "duration_sec": float(probe.get("duration") or 0),
                        "projection": probe.get("projection"),
                        "camera_id": row.get("camera_id"),
                        "camera_role": "360" if probe.get("projection") == "equirect" else "handheld",
                        "confidence": float(row.get("confidence") or 0)})
    landmarks = {}
    for row in original:
        shot = row.get("spherical_shot") or {}
        kind = str(shot.get("type") or "")
        if kind and kind not in landmarks and shot.get("yaw") is not None:
            landmarks[kind] = {key: shot[key] for key in
                               ("yaw", "pitch", "fov", "roll", "projection_preset",
                                "projection_control", "weight", "subject") if key in shot}
    bars = sorted({first, last, *(float(row["master_start_sec"]) for row in original)})
    settings = copy.deepcopy(project["settings"])
    settings["spherical_landmarks"] = landmarks
    if policy not in {"a09", "a10"}:
        raise ValueError("unknown director policy")
    settings["edit"]["director_policy"] = policy
    coverage = {"platform": "youtube", "window": {"start_sec": first,
                "duration_sec": last - first, "trim_end_sec": last}, "sources": sources}
    beats = {"bars_sec": bars, "sections_sec": [], "tempo": 110.0}
    began = time.perf_counter()
    plan = _youtube_multicam_plan(coverage, beats, settings)
    meta = {"planner_wall_sec": round(time.perf_counter() - began, 3), "policy": policy,
            "a09_shots": len(original), "a10_shots": len(plan["segments"]),
            "start_sec": first, "end_sec": last,
            "source_count": len(sources), "recovered_landmark_types": sorted(landmarks),
            "beat_grid": "A09 cut boundaries; original beat analysis unavailable",
            "source_roles": "360 by projection; remaining roles inferred handheld"}
    return plan, meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("project", "a09_plan", "output"):
        parser.add_argument("--" + name.replace("_", "-"), required=True, type=Path)
    args = parser.parse_args()
    plan, metadata = replay(args.project, args.a09_plan)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
    args.output.with_name("a10_replay_provenance.json").write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")
    print(json.dumps(metadata, indent=2, sort_keys=True))

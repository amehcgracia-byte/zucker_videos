"""Metadata-only A09/A10 replay over an existing edit plan. Never opens video."""
from __future__ import annotations

import argparse
import collections
import json
import math
import time
from pathlib import Path

from core import stage_sequence_a10 as a10


def camera_type(segment):
    return "360" if str(segment.get("projection") or "").lower() in {"equirect", "raw_insv"} else "flat"


def composition(segment):
    shot = segment.get("spherical_shot") or {}
    if shot:
        return {"view": str(shot.get("type") or ""),
                "x": (float(shot.get("yaw") or 0.0) % 360) / 360,
                "y": (float(shot.get("pitch") or 0.0) + 90) / 180,
                "scale": 95 / max(1, float(shot.get("fov") or 95))}
    return {"view": "unknown"}


def metrics(segments):
    counts = collections.Counter(str(s["camera_id"]) for s in segments)
    types = collections.Counter(camera_type(s) for s in segments)
    duration = sum(float(s["duration_sec"]) for s in segments)
    alternations = sum(camera_type(a) != camera_type(b) for a, b in zip(segments, segments[1:]))
    repeated = 0
    history = []
    for s in segments:
        candidate = {"camera_type": camera_type(s), "composition": composition(s)}
        start = float(s["master_start_sec"])
        if any(start - when <= 45 and a10.composition_similarity(candidate, old) >= .88 for when, old in history[-8:]):
            repeated += 1
        history.append((start, candidate))
    return {"shots": len(segments), "camera_counts": dict(counts), "type_counts": dict(types),
            "type_alternations": alternations, "duration_sec": round(duration, 6),
            "min_shot_sec": round(min(float(s["duration_sec"]) for s in segments), 6),
            "max_shot_sec": round(max(float(s["duration_sec"]) for s in segments), 6),
            "descriptor_repeats": repeated}


def compare(project_path: Path, plan_path: Path):
    start_clock = time.perf_counter()
    project = json.loads(project_path.read_text())
    reference = json.loads(plan_path.read_text())["segments"]
    by_path = {str(s["source_path"]): s for s in reference}
    offsets = {path: float(s["master_start_sec"]) - float(s["clip_start_sec"]) for path, s in by_path.items()}
    source_rows = []
    for item in project["inputs"]["videos"]:
        path = str(item["path"])
        if path in by_path:
            example = by_path[path]
            source_rows.append({"path": path, "source_id": a10.source_key(item),
                                "camera_id": example["camera_id"], "camera_type": camera_type(example),
                                "duration_sec": float(item["probe"]["duration"]),
                                "offset_sec": offsets[path]})
    if len(source_rows) != 4:
        raise ValueError("expected four registered SpaceJam sources")
    original_settings = project["settings"]["edit"]
    roles = original_settings["camera_role_weights"]
    role_360 = float(roles["360"]) / 100
    flat_share = 1 - role_360
    flat_count = sum(s["camera_type"] == "flat" for s in source_rows)
    targets = {s["camera_id"]: role_360 if s["camera_type"] == "360" else flat_share / flat_count
               for s in source_rows}
    config = a10.configuration(original_settings)
    chosen_seconds = collections.defaultdict(float)
    history = []
    replay = []
    traces = []
    spherical_shots = [s["spherical_shot"] for s in reference if s.get("spherical_shot")]
    sphere_index = 0
    for index, original in enumerate(reference):
        start = float(original["master_start_sec"])
        duration = float(original["duration_sec"])
        end = start + duration
        def candidates_at(begin, finish):
            result = []
            for source in source_rows:
                clip_start = begin - source["offset_sec"]
                if clip_start < -1e-4 or finish - source["offset_sec"] > source["duration_sec"] + 1e-4:
                    continue
                comp = {"view": "unknown"}
                if source["camera_type"] == "360" and spherical_shots:
                    comp = composition({"spherical_shot": spherical_shots[sphere_index % len(spherical_shots)]})
                result.append({"source_id": source["source_id"], "camera_id": source["camera_id"],
                               "camera_type": source["camera_type"], "quality": 1.0,
                               "source_start_sec": clip_start,
                               "source_end_sec": finish - source["offset_sec"],
                               "composition": comp})
            return result
        candidates = candidates_at(start, end)
        if not candidates:
            raise ValueError(f"no original covers slot {index}")
        next_candidates = candidates_at(end, end + float(reference[index + 1]["duration_sec"])) if index + 1 < len(reference) else []
        selected, rows = a10.choose(candidates, history, chosen_seconds, targets, start, duration,
                                    config, next_candidates)
        source = next(s for s in source_rows if s["source_id"] == selected["source_id"])
        clip_start = start - source["offset_sec"]
        segment = {"camera_id": source["camera_id"], "projection": "equirect" if source["camera_type"] == "360" else None,
                   "master_start_sec": start, "clip_start_sec": clip_start, "duration_sec": duration,
                   "source_id": source["source_id"]}
        if source["camera_type"] == "360" and spherical_shots:
            segment["spherical_shot"] = spherical_shots[sphere_index % len(spherical_shots)]
            sphere_index += 1
        replay.append(segment)
        chosen_seconds[source["camera_id"]] += duration
        history.append({**selected, "target_start_sec": start})
        traces.append(a10.trace_record(f"spacejam-{index+1:03d}", f"slot-group-{index//4:03d}",
                                        start, end, rows, selected, clip_start, clip_start + duration,
                                        {"replayed_existing_pose": source["camera_type"] == "360"}, config))
    # Same target slots and fixed per-source offsets imply the same audio sync.
    for original, current in zip(reference, replay):
        if not math.isclose(original["master_start_sec"], current["master_start_sec"], abs_tol=1e-6) or not math.isclose(original["duration_sec"], current["duration_sec"], abs_tol=1e-6):
            raise AssertionError("target timing changed")
    intervals = collections.defaultdict(list)
    for segment in replay:
        begin = float(segment["clip_start_sec"])
        finish = begin + float(segment["duration_sec"])
        source = next(item for item in source_rows if item["source_id"] == segment["source_id"])
        if begin < -1e-4 or finish > source["duration_sec"] + 1e-4:
            raise AssertionError("source interval outside registered original")
        intervals[segment["source_id"]].append((begin, finish))
    for source_intervals in intervals.values():
        ordered = sorted(source_intervals)
        if any(left[1] > right[0] + 1e-4 for left, right in zip(ordered, ordered[1:])):
            raise AssertionError("source moment reused in distinct shots")
    result = {"mode": "metadata_replay_neutral_quality_not_full_stage_replan",
              "limitations": ["A09 export omitted per-window quality and music evidence",
                              "resolved physical-camera role targets were not exported; replay uses 50% spherical and splits 50% equally across three flat sources",
                              "A10 360 poses reuse A09 recipes in order; no new visual analysis",
                              "flat compositions have no measured position/scale; image-level repeats unknown"],
              "a09": metrics(reference), "a10": metrics(replay),
              "a10_trace_digest": a10.trace_digest(traces),
              "timing_and_source_intervals": "pass",
              "elapsed_sec": round(time.perf_counter() - start_clock, 4)}
    return result, traces


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    args = parser.parse_args()
    result, trace = compare(args.project, args.plan)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    args.trace.write_text(json.dumps(trace, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2, sort_keys=True))

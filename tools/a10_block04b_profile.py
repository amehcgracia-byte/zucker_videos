"""Profile comparable A09/A10 Stage replans without decoding or rendering."""
from __future__ import annotations

import argparse
import cProfile
import json
import pstats
from pathlib import Path

from tools.a10_spacejam_replan import replay


def profile(project: Path, plan: Path):
    # Warm Python imports equally; measured CPU values include cProfile overhead.
    replay(project, plan, "a09")
    replay(project, plan, "a10")
    result = {}
    targets = {
        "planner_total": "_youtube_multicam_plan",
        "candidate_generation": "a10_option",
        "identity_window_lookup": "stage_identity_for_window",
        "sequence_selection": "choose",
        "candidate_scoring": "score_candidate",
        "composition_similarity": "composition_similarity",
        "spherical_geometry_guard": "inspect_spherical",
        "flat_geometry_guard": "repair_auto_flat",
        "trace_records": "trace_record",
        "trace_digest": "trace_digest",
        "spherical_pose_options": "_available_spherical_shots",
    }
    for policy in ("a09", "a10"):
        profiler = cProfile.Profile()
        profiler.enable()
        output, _ = replay(project, plan, policy)
        profiler.disable()
        stats = pstats.Stats(profiler).stats
        rows = {}
        for label, name in targets.items():
            found = [(key, value) for key, value in stats.items() if key[2] == name]
            rows[label] = {"calls": sum(value[1] for _, value in found),
                           "self_cpu_sec": round(sum(value[2] for _, value in found), 6),
                           "cumulative_cpu_sec": round(sum(value[3] for _, value in found), 6)}
        replay_cpu = next(value[3] for key, value in stats.items() if key[2] == "replay")
        rows["replay_preparation"] = {"calls": 1, "self_cpu_sec": None,
                                       "cumulative_cpu_sec": round(max(0, replay_cpu - rows["planner_total"]["cumulative_cpu_sec"]), 6)}
        cache_calls = sum(value[1] for key, value in stats.items()
                          if key[2] in {"load_or_compute", "load_cached_reel_framing",
                                        "load_cached_operator_presence"})
        result[policy] = {"shots": len(output["segments"]), "measurements": rows,
                          "total_profiled_cpu_sec": round(sum(value[2] for value in stats.values()), 6),
                          "cache_read_calls": cache_calls,
                          "note": "cumulative function times overlap; do not sum buckets"}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = profile(args.project, args.plan)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2))

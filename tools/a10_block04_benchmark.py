"""Bounded, read-only SpaceJam planner and one-frame cache benchmark.

Writes only the requested output JSON under A10 work; never edits a project.
"""
from __future__ import annotations

import argparse
import json
import resource
import statistics
import time
from pathlib import Path

from core.musician_evidence_a10 import load_or_compute
from tools.a10_spacejam_replan import replay


def measured(fn):
    before = resource.getrusage(resource.RUSAGE_SELF)
    wall = time.perf_counter()
    cpu = time.process_time()
    value = fn()
    after = resource.getrusage(resource.RUSAGE_SELF)
    return value, {"wall_sec": round(time.perf_counter() - wall, 6),
                   "cpu_sec": round(time.process_time() - cpu, 6),
                   "peak_rss_bytes": after.ru_maxrss,
                   "disk_input_blocks_delta": after.ru_inblock - before.ru_inblock,
                   "disk_output_blocks_delta": after.ru_oublock - before.ru_oublock,
                   "gpu": "unavailable", "transfer_bytes": "unavailable"}


def one_frame_observations(pilot: Path):
    """Use previously measured real detector output; no repeated video decode."""
    rows = json.loads(pilot.read_text())["rows"]
    boxes = next(row["boxes"] for row in rows if row["label"] == "flat_alternative")
    return [{"observation_id": f"real-{index}", "time_sec": 1.0,
             "box": [max(0.0, min(1.0, float(v))) for v in box["coords"]],
             "confidence": float(box["confidence"])} for index, box in enumerate(boxes)]


def run(project: Path, a09_plan: Path, sample: Path, pilot: Path, cache_root: Path):
    output = {"scope": "cached real detections; association only; read-only reconstructed SpaceJam Stage plan",
              "cache_root": str(cache_root), "cases": {}}
    project_data, output["stages_metadata_import"] = measured(lambda: json.loads(project.read_text()))
    output["project_input_count"] = len(project_data.get("inputs", {}).get("videos", []))
    plan_data, output["stages_editor_plan_load"] = measured(lambda: json.loads(a09_plan.read_text()))
    output["stages_cut_review"] = measured(lambda: sum(float(s["duration_sec"]) for s in plan_data["segments"]))[1]
    planner_trials = {"a09": [], "a10": []}
    for _ in range(3):
        for policy in ("a09", "a10"):
            (plan, meta), timing = measured(lambda p=policy: replay(project, a09_plan, p))
            planner_trials[policy].append({**timing, "shots": len(plan["segments"]),
                                           "duration_sec": round(sum(float(s["duration_sec"]) for s in plan["segments"]), 6),
                                           "decision_digest": plan.get("decision_trace_digest", ""),
                                           "replay_internal_sec": meta["planner_wall_sec"]})
    for policy, trials in planner_trials.items():
        output[f"planner_{policy}"] = {**trials[-1],
                                       "wall_sec": round(statistics.median(t["wall_sec"] for t in trials), 6),
                                       "cpu_sec": round(statistics.median(t["cpu_sec"] for t in trials), 6),
                                       "trials": trials}
    calls = []

    def compute():
        calls.append(1)
        return one_frame_observations(pilot)

    def case(name, model="ssd-caffe-existing", params=None):
        params = params or {"sample_sec": 1.0, "width": 640, "confidence": 0.28}
        (profile, hit), timing = measured(lambda: load_or_compute(sample, "flat-sample", model,
                                                                  params, compute, cache_root=cache_root))
        output["cases"][name] = {**timing, "cache_hit": hit,
                                 "analyses_executed_total": len(calls),
                                 "observations": len(profile["observations"]),
                                 "result_fingerprint": json.dumps(profile, sort_keys=True)}

    case("cold")
    case("warm")
    case("reopen")
    case("one_cut_changed")
    case("editorial_parameter_changed")
    case("same_original_other_project")
    case("push_after_stage")
    # A true analysis input change must invalidate only this profile.
    case("sample_parameter_changed", params={"sample_sec": 1.0, "width": 640, "confidence": 0.30})
    fingerprints = {row.pop("result_fingerprint") for name, row in output["cases"].items()
                    if name != "sample_parameter_changed"}
    output["cached_results_exact"] = len(fingerprints) == 1
    output["analysis_calls"] = len(calls)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for field in ("project", "a09_plan", "sample", "pilot", "cache_root", "output"):
        parser.add_argument("--" + field.replace("_", "-"), required=True, type=Path)
    args = parser.parse_args()
    result = run(args.project, args.a09_plan, args.sample, args.pilot, args.cache_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"planner_a09": result["planner_a09"]["wall_sec"],
                      "planner_a10": result["planner_a10"]["wall_sec"],
                      "cache_cases": result["cases"], "analysis_calls": result["analysis_calls"]}, indent=2))

"""Compare A10 selection before/after on captured real SpaceJam candidate inputs."""
from __future__ import annotations

import argparse
import copy
import json
import statistics
import subprocess
import time
import types
from pathlib import Path

from core import stage_sequence_a10 as current
from tools.a10_spacejam_replan import replay


def run(project: Path, plan: Path, baseline_commit: str):
    source = subprocess.check_output(["git", "show", f"{baseline_commit}:core/stage_sequence_a10.py"], text=True)
    baseline = types.ModuleType("a10_baseline_selector")
    exec(compile(source, "a10_baseline_selector", "exec"), baseline.__dict__)
    calls = []
    original = current.choose

    def capture(*args, **kwargs):
        calls.append((copy.deepcopy(args), copy.deepcopy(kwargs)))
        return original(*args, **kwargs)

    current.choose = capture
    try:
        actual, _ = replay(project, plan, "a10")
    finally:
        current.choose = original
    for args, kwargs in calls:
        old = baseline.choose(*copy.deepcopy(args), **copy.deepcopy(kwargs))
        new = original(*copy.deepcopy(args), **copy.deepcopy(kwargs))
        if old != new:
            raise AssertionError("optimized selector changed a candidate decision or trace score")
    results = {"baseline": [], "optimized": []}
    for trial in range(7):
        for label, fn in (("baseline", baseline.choose), ("optimized", original)) if trial % 2 == 0 else (
                ("optimized", original), ("baseline", baseline.choose)):
            started = time.perf_counter(); cpu = time.process_time()
            for args, kwargs in calls:
                fn(*args, **kwargs)
            results[label].append({"wall_sec": time.perf_counter() - started,
                                   "cpu_sec": time.process_time() - cpu})
    return {"captured_decisions": len(calls), "all_decisions_and_scores_identical": True,
            "plan_digest": actual.get("decision_trace_digest"),
            "baseline_commit": baseline_commit, "trials": results,
            "median_cpu_sec": {key: statistics.median(row["cpu_sec"] for row in values)
                               for key, values in results.items()},
            "median_wall_sec": {key: statistics.median(row["wall_sec"] for row in values)
                                for key, values in results.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--baseline", default="2eb09c6")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.project, args.plan, args.baseline)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({key: value for key, value in report.items() if key != "trials"}, indent=2))

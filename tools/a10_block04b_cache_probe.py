"""Bounded real-detector cache probe on three original-source SpaceJam instants."""
from __future__ import annotations

import argparse
import hashlib
import json
import resource
import time
from pathlib import Path

from core.musician_evidence_a10 import load_or_compute, push_identity_for_window, stage_identity_for_window
from core.operator_avoidance import _model_paths
from tools.a10_block04b_detector_eval import infer, normalized, refined_dedup


def fingerprint(profile):
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()


def run(mode: str, frames: Path, cache_root: Path, output: Path):
    import cv2
    import numpy as np
    manifest = json.loads((frames / "manifest.json").read_text())
    entries = sorted((row for row in manifest["rows"] if row["camera"] == "flat1"
                      and row["target_sec"] in (200, 201, 202)), key=lambda row: row["target_sec"])
    if len(entries) != 3:
        raise RuntimeError("three real source instants required")
    source = Path(entries[0]["source_path"])
    proto, model = _model_paths()
    model_sha = hashlib.sha256(model.read_bytes()).hexdigest()
    common = {"model_sha256": model_sha, "times_sec": [row["source_sec"] for row in entries],
              "width": 640, "threshold": .28}
    calls = []
    net = None
    lut = np.array([int(((i / 255) ** .6) * 255) for i in range(256)], dtype=np.uint8)

    def compute(params):
        nonlocal net
        calls.append(params["variant"])
        if net is None:
            net = cv2.dnn.readNetFromCaffe(str(proto), str(model))
        observations = []
        for entry in entries:
            frame = cv2.imread(str(frames / entry["image"]))
            if frame is None:
                raise RuntimeError("original-source sample missing")
            enhanced = cv2.LUT(frame, lut) if float(np.median(frame)) < 45 else frame
            boxes = infer(net, enhanced)
            if params["variant"] == "gamma_tiles_dedup":
                for left, right in ((0.0, .6), (.4, 1.0)):
                    for row in infer(net, enhanced[:, int(left * 640):int(right * 640)]):
                        b = row["box"]
                        boxes.append({"confidence": row["confidence"],
                                      "box": [left + b[0] * (right - left), b[1],
                                              left + b[2] * (right - left), b[3]]})
                boxes = refined_dedup(normalized(boxes, .28))
            else:
                boxes = normalized(boxes, .28)
            for index, row in enumerate(boxes):
                observations.append({"observation_id": f"{entry['target_sec']}:{index}",
                                     "time_sec": entry["source_sec"],
                                     "box": row["box"], "confidence": row["confidence"]})
        return observations

    def measure(name, params, *, forbid_compute=False):
        started = time.perf_counter(); cpu = time.process_time()

        def producer():
            if forbid_compute:
                raise AssertionError("analysis reran on cache hit")
            return compute(params)

        profile, hit = load_or_compute(source, "flat1", "mobilenetssd-caffe", params,
                                       producer, cache_root=cache_root)
        return profile, {"wall_sec": round(time.perf_counter() - started, 6),
                         "cpu_sec": round(time.process_time() - cpu, 6),
                         "cache_hit": hit, "analysis_calls_in_process": len(calls),
                         "observations": len(profile["observations"]),
                         "profile_sha256": fingerprint(profile),
                         "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}

    params = {**common, "variant": "gamma_tiles_dedup"}
    if mode == "initial":
        result = {"scope": "existing Caffe detector on three real original-source frames; isolated global Cache directory",
                  "cases": {}}
        first, result["cases"]["cold"] = measure("cold", params)
        for name in ("warm", "one_cut_changed", "editorial_parameter_changed",
                     "same_original_other_project", "push_consumer_after_stage"):
            profile, result["cases"][name] = measure(name, params, forbid_compute=True)
            assert profile == first and result["cases"][name]["cache_hit"]
        altered = {**common, "variant": "gamma"}
        _, result["cases"]["analysis_parameter_changed"] = measure("analysis_parameter_changed", altered)
        start, end = entries[0]["source_sec"], entries[-1]["source_sec"] + 1
        from core.stages.edit import _reel_promo_plan_pass
        source_record = {"path": str(source), "source_path": str(source), "camera_id": "flat1",
                         "duration_sec": 815.52}
        reel = {"platform": "reel", "window": {"start_sec": start, "duration_sec": 20},
                "single_source_reel": True, "sources": [source_record]}
        settings = {"wizard": {"smart_loop": False, "reel_duration_sec": 20}}
        without_profile = _reel_promo_plan_pass(reel, {}, settings, None, check_damage=False)
        reel["sources"] = [{**source_record, "musician_evidence": first}]
        with_profile = _reel_promo_plan_pass(reel, {}, settings, None, check_damage=False)
        push_segment = with_profile["segments"][0]
        editorial_unchanged = {k: v for k, v in push_segment.items() if k != "musician_evidence"} == without_profile["segments"][0]
        result["consumer_probe"] = {"stage": stage_identity_for_window(first, start, end),
                                    "push_read_only": push_identity_for_window(first, start, end),
                                    "push_plan_consumed_profile": push_segment.get("musician_evidence") == push_identity_for_window(first, start, end),
                                    "push_editorial_unchanged": editorial_unchanged,
                                    "same_profile_sha256": fingerprint(first)}
        assert not result["cases"]["cold"]["cache_hit"]
        assert result["cases"]["analysis_parameter_changed"]["analysis_calls_in_process"] == 2
    elif mode == "reopen":
        result = json.loads(output.read_text())
        profile, result["cases"]["reopen_new_process"] = measure("reopen_new_process", params, forbid_compute=True)
        assert result["cases"]["reopen_new_process"]["cache_hit"]
        assert result["cases"]["reopen_new_process"]["profile_sha256"] == result["cases"]["cold"]["profile_sha256"]
        result["consumer_probe"]["reopened_profile_sha256"] = fingerprint(profile)
    else:
        raise ValueError("mode must be initial or reopen")
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("initial", "reopen"), required=True)
    parser.add_argument("--frames", type=Path, required=True)
    parser.add_argument("--cache-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.mode, args.frames, args.cache_root, args.output)
    print(json.dumps({"cases": {key: {"wall_sec": row["wall_sec"], "cache_hit": row["cache_hit"]}
                                 for key, row in report["cases"].items()},
                      "consumer_probe": report["consumer_probe"]}, indent=2))

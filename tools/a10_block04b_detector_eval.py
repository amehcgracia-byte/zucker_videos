"""Evaluate existing MobileNetSSD preprocessing on a bounded annotated sample."""
from __future__ import annotations

import argparse
import json
import resource
import statistics
import time
from pathlib import Path

import cv2
import numpy as np

from core.operator_avoidance import _model_paths


def infer(net, frame, threshold=.15):
    blob = cv2.dnn.blobFromImage(cv2.resize(frame, (300, 300)), .007843, (300, 300), 127.5)
    net.setInput(blob)
    detections = net.forward()
    return [{"confidence": float(row[2]), "box": [float(v) for v in row[3:7]]}
            for row in detections[0, 0] if int(row[1]) == 15 and float(row[2]) >= threshold]


def iou(a, b):
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    aa = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    bb = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    return intersection / max(1e-9, aa + bb - intersection)


def nms(boxes):
    kept = []
    for row in sorted(boxes, key=lambda item: -item["confidence"]):
        box = row["box"]
        if all(iou(box, other["box"]) < .45 for other in kept):
            kept.append(row)
    return kept


def refined_dedup(boxes):
    """Prefer a complete body to a duplicate head/torso box from overlapping tiles."""
    def priority(row):
        box = row["box"]
        area = max(0, box[2] - box[0]) * max(0, box[3] - box[1])
        return row["confidence"] * area ** .5

    kept = []
    for row in sorted(boxes, key=priority, reverse=True):
        box = row["box"]
        center = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        duplicate = False
        for other in kept:
            overlap = iou(box, other["box"])
            other_box = other["box"]
            other_center = ((other_box[0] + other_box[2]) / 2, (other_box[1] + other_box[3]) / 2)
            if overlap >= .25 or (row["confidence"] < .4 and other["confidence"] > .7
                                  and overlap > .05 and abs(center[0] - other_center[0]) < .11
                                  and abs(center[1] - other_center[1]) < .25):
                duplicate = True
                break
        if not duplicate:
            kept.append(row)
    return kept


def normalized(rows, threshold):
    result = []
    for row in rows:
        box = [max(0.0, min(1.0, x)) for x in row["box"]]
        if row["confidence"] >= threshold and box[2] > box[0] and box[3] > box[1]:
            result.append({"box": box, "confidence": round(row["confidence"], 4)})
    return nms(result)


def score(predictions, truth):
    pairs = sorted(((iou(pred["box"], [v / (640 if k % 2 == 0 else 360) for k, v in enumerate(person["box"])]) , pi, gi)
                    for pi, pred in enumerate(predictions) for gi, person in enumerate(truth)), reverse=True)
    matched_predictions, matched_truth = set(), set()
    matched = []
    for overlap, pi, gi in pairs:
        if pi in matched_predictions or gi in matched_truth:
            continue
        threshold = .2 if truth[gi]["partial"] else .3
        if overlap < threshold:
            continue
        matched_predictions.add(pi); matched_truth.add(gi)
        matched.append({"prediction": pi, "ground_truth": gi, "iou": round(overlap, 4),
                        "identity": truth[gi]["identity"]})
    return {"tp": len(matched), "fp": len(predictions) - len(matched),
            "fn": len(truth) - len(matched), "matches": matched}


def evaluate(frames: Path, annotations: Path):
    truth = json.loads(annotations.read_text())
    proto, model = _model_paths()
    began = time.perf_counter()
    net = cv2.dnn.readNetFromCaffe(str(proto), str(model))
    model_load_sec = time.perf_counter() - began
    lut = np.array([int(((i / 255) ** .6) * 255) for i in range(256)], dtype=np.uint8)
    output = {"model": "existing MobileNetSSD Caffe", "opencv": cv2.__version__,
              "model_load_sec": round(model_load_sec, 6), "rows": [], "variants": {}}
    all_times = {key: [] for key in ("baseline", "lower_threshold", "gamma", "gamma_tiles", "gamma_tiles_dedup")}
    for annotated in truth["rows"]:
        frame = cv2.imread(str(frames / annotated["image"]))
        if frame is None or frame.shape[:2] != (360, 640):
            raise RuntimeError(f"invalid frame {annotated['image']}")
        preprocess_started = time.perf_counter()
        median = float(np.median(frame))
        enhanced = cv2.LUT(frame, lut) if median < 45 else frame
        preprocess_time = time.perf_counter() - preprocess_started
        started = time.perf_counter(); baseline_raw = infer(net, frame); baseline_time = time.perf_counter() - started
        if enhanced is frame:
            gamma_raw, gamma_time = baseline_raw, 0.0
        else:
            started = time.perf_counter(); gamma_raw = infer(net, enhanced); gamma_time = time.perf_counter() - started
        tiled = list(gamma_raw)
        started = time.perf_counter()
        for left, right in ((0.0, .6), (.4, 1.0)):
            crop = enhanced[:, int(left * 640):int(right * 640)]
            for row in infer(net, crop):
                box = row["box"]
                tiled.append({"confidence": row["confidence"],
                              "box": [left + box[0] * (right - left), box[1],
                                      left + box[2] * (right - left), box[3]]})
        tile_extra = time.perf_counter() - started
        variants = {"baseline": normalized(baseline_raw, .28),
                    "lower_threshold": normalized(baseline_raw, .15),
                    "gamma": normalized(gamma_raw, .28),
                    "gamma_tiles": normalized(tiled, .28)}
        dedup_started = time.perf_counter()
        variants["gamma_tiles_dedup"] = refined_dedup(variants["gamma_tiles"])
        dedup_time = time.perf_counter() - dedup_started
        all_times["baseline"].append(baseline_time)
        all_times["lower_threshold"].append(baseline_time)
        selected_full_time = gamma_time if enhanced is not frame else baseline_time
        all_times["gamma"].append(preprocess_time + selected_full_time)
        all_times["gamma_tiles"].append(preprocess_time + selected_full_time + tile_extra)
        all_times["gamma_tiles_dedup"].append(preprocess_time + selected_full_time + tile_extra + dedup_time)
        output["rows"].append({"image": annotated["image"], "camera": annotated["camera"],
                               "median_luma": round(median, 2), "truth_people": len(annotated["people"]),
                               "truth_partial": sum(p["partial"] for p in annotated["people"]),
                               "variants": {key: {"detections": value, **score(value, annotated["people"])}
                                            for key, value in variants.items()}})
    for key, samples in all_times.items():
        rows = [row["variants"][key] for row in output["rows"]]
        tp, fp, fn = (sum(row[field] for row in rows) for field in ("tp", "fp", "fn"))
        output["variants"][key] = {"tp": tp, "fp": fp, "fn": fn,
                                   "precision": round(tp / max(1, tp + fp), 4),
                                   "recall": round(tp / max(1, tp + fn), 4),
                                   "inference_sec_total": round(sum(samples), 4),
                                   "inference_sec_per_frame": round(statistics.mean(samples), 4)}
    output["peak_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--frames", type=Path, required=True)
    parser.add_argument("--annotations", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = evaluate(args.frames, args.annotations)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result["variants"], indent=2))

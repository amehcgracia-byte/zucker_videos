"""Measure conservative A10 tracking against a tiny annotated real sequence."""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

from core.musician_evidence_a10 import track


def evaluate(detector_json: Path, reference_json: Path, variant: str = "gamma_tiles_dedup") -> dict:
    detections = json.loads(detector_json.read_text())
    reference = {row["image"]: row for row in json.loads(reference_json.read_text())["rows"]}
    by_camera = defaultdict(list)
    truth_by_observation = {}
    for row in detections["rows"]:
        image = row["image"]
        if image not in reference:
            continue
        time_sec = float(image[1:5])
        camera = row["camera"]
        data = row["variants"][variant]
        matches = {match["prediction"]: match["ground_truth"] for match in data["matches"]}
        for index, prediction in enumerate(data["detections"]):
            observation_id = f"{image}:{index}"
            by_camera[camera].append({"observation_id": observation_id, "time_sec": time_sec,
                                      "box": prediction["box"], "confidence": prediction["confidence"]})
            truth_by_observation[observation_id] = (
                reference[image]["people"][matches[index]]["identity"] if index in matches else None)
    result = {"variant": variant, "cameras": {}, "matched_labeled_detections": 0,
              "confident_labeled_associations": 0,
              "fragmented_identities": 0, "wrong_fusions": 0}
    for camera, observations in sorted(by_camera.items()):
        profile = track(observations, camera)
        predictions = defaultdict(set)
        labels = defaultdict(set)
        rows = []
        for association in profile["observations"]:
            label = truth_by_observation[association["observation_id"]]
            confirmed = association["identity_id"] if association["identity_confidence"] >= .65 else None
            if label:
                result["matched_labeled_detections"] += 1
                if confirmed:
                    result["confident_labeled_associations"] += 1
                    predictions[confirmed].add(label)
                    labels[label].add(confirmed)
            rows.append({"observation_id": association["observation_id"],
                         "truth_identity": label, "predicted_identity": confirmed,
                         "confidence": association["identity_confidence"],
                         "association": association["association"]})
        wrong_fusions = sum(len(values) > 1 for values in predictions.values())
        fragments = sum(max(0, len(values) - 1) for values in labels.values())
        result["wrong_fusions"] += wrong_fusions
        result["fragmented_identities"] += fragments
        result["cameras"][camera] = {"observations": len(observations),
                                     "confident_associations": sum(bool(r["predicted_identity"]) for r in rows),
                                     "wrong_fusions": wrong_fusions, "fragmented_identities": fragments,
                                     "rows": rows}
    result["cross_camera_links_produced"] = 0
    result["manual_cross_camera_references"] = ["M1: 360/flat3", "M2: 360/flat3", "M3: 360/flat2/flat3"]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = evaluate(args.detector, args.reference)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps({key: value for key, value in result.items() if key != "cameras"}, indent=2))

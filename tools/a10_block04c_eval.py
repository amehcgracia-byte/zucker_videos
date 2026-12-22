"""Read-only SpaceJam comparison using the existing 04B stills and detections."""
from __future__ import annotations

import argparse
import hashlib
import json
import resource
import time
from collections import defaultdict
from pathlib import Path

from core.musician_evidence_a10 import _iou, track
from core.stage_map_a10 import contextual_links, load_or_compute_context


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def calibration(frames: Path, time_sec: int) -> dict:
    import cv2
    import numpy as np
    a = cv2.imread(str(frames / f"t{time_sec:04d}_360.jpg"), cv2.IMREAD_GRAYSCALE)
    b = cv2.imread(str(frames / f"t{time_sec:04d}_flat3.jpg"), cv2.IMREAD_GRAYSCALE)
    if a is None or b is None:
        raise FileNotFoundError("reference still unavailable")
    sift = cv2.SIFT_create()
    k1, d1 = sift.detectAndCompute(a, None)
    k2, d2 = sift.detectAndCompute(b, None)
    good = [] if d1 is None or d2 is None else [x for x, y in cv2.BFMatcher().knnMatch(d1, d2, k=2)
                                               if x.distance < .72 * y.distance]
    if len(good) < 4:
        return {"validated": False, "matches": len(good), "inliers": 0, "reason": "few_features"}
    src = np.float32([k1[x.queryIdx].pt for x in good])
    dst = np.float32([k2[x.trainIdx].pt for x in good])
    h, mask = cv2.findHomography(src, dst, cv2.RANSAC, 4)
    if h is None or mask is None:
        return {"validated": False, "matches": len(good), "inliers": 0, "reason": "no_homography"}
    n = int(mask.sum())
    projected = cv2.perspectiveTransform(src.reshape(-1, 1, 2), h).reshape(-1, 2)
    error = float(np.median(np.linalg.norm(projected[mask[:, 0] > 0] - dst[mask[:, 0] > 0], axis=1)))
    norm = np.diag([640.0, 360.0, 1.0])
    normalized = np.linalg.inv(norm) @ h @ norm
    # A low-inlier fit can map a logo or player rather than the stage.
    valid = n >= 15 and n / len(good) >= .45 and error < 4 and float(np.linalg.det(h)) > 0
    return {"validated": bool(valid), "matches": len(good), "inliers": n,
            "inlier_ratio": round(n / len(good), 4), "median_inlier_error_px": round(error, 3),
            "homography": normalized.tolist(),
            "reason": "background_geometry_candidate" if valid else "weak_geometry"}


def observations(detector: dict, reference: dict) -> tuple[list[dict], dict[str, str | None], dict[str, str]]:
    ref = {row["image"]: row for row in reference["rows"]}
    by_camera = defaultdict(list)
    truth = {}
    for row in detector["rows"]:
        if row["image"] not in ref:
            continue
        data = row["variants"]["gamma_tiles_dedup"]
        matches = {m["prediction"]: m["ground_truth"] for m in data["matches"]}
        for index, box in enumerate(data["detections"]):
            oid = f"{row['image']}:{index}"
            by_camera[row["camera"]].append({"observation_id": oid,
                                              "time_sec": float(row["image"][1:5]),
                                              "camera_id": row["camera"],
                                              "box": box["box"], "confidence": box["confidence"]})
            truth[oid] = ref[row["image"]]["people"][matches[index]]["identity"] if index in matches else None
    all_rows, anchors = [], {}
    for camera, rows in by_camera.items():
        profile = track(rows, camera)
        confirmed = [r for r in profile["observations"] if r.get("identity_id")
                     and r.get("identity_confidence", 0) >= .65]
        profile_by_id = {r["observation_id"]: r for r in profile["observations"]}
        for row in rows:
            current = profile_by_id[row["observation_id"]]
            anchor = current.get("identity_id") if current.get("identity_confidence", 0) >= .65 else None
            if anchor is None:
                nearby = sorted(((abs(other["time_sec"] - row["time_sec"]), -_iou(other["box"], row["box"]), other)
                                 for other in confirmed if 0 < abs(other["time_sec"] - row["time_sec"]) <= 1.1
                                 and _iou(other["box"], row["box"]) >= .2),
                                key=lambda item: (item[0], item[1], item[2]["observation_id"]))
                if nearby and (len(nearby) == 1 or nearby[0][2]["identity_id"] == nearby[1][2]["identity_id"]
                               or nearby[0][1] < nearby[1][1] - .15):
                    anchor = nearby[0][2]["identity_id"]
            enriched = {**row, "local_anchor": anchor}
            all_rows.append(enriched)
            if anchor:
                anchors[row["observation_id"]] = anchor
    return all_rows, truth, anchors


def run(sample: Path, output: Path, cache_root: Path) -> dict:
    total_wall = time.perf_counter(); total_cpu = time.process_time()
    detector_path = sample / "identity_detector_eval.json"
    reference_path = sample / "identity_reference.json"
    detector = json.loads(detector_path.read_text())
    reference = json.loads(reference_path.read_text())
    obs, truth, anchors = observations(detector, reference)
    frames = sample / "frames"
    inputs = {"detections_sha256": _sha(detector_path), "reference_schema": reference["method"],
              "frame_sha256": {str(t): [_sha(frames / f"t{t:04d}_360.jpg"),
                                         _sha(frames / f"t{t:04d}_flat3.jpg")]
                               for t in (200, 201, 202, 450, 690)},
              "calibration": "sift-ransac-v1", "identity_context": "two_unique_temporal_supports-v1"}

    def compute():
        geometry = {float(t): calibration(frames, t) for t in (200, 201, 202, 450, 690)}
        result = contextual_links(obs, geometry, source_camera="360", reference_camera="flat3")
        result["calibrations"] = {str(int(t)): row for t, row in geometry.items()}
        return result

    begin_wall = time.perf_counter(); begin_cpu = time.process_time()
    context, hit = load_or_compute_context(inputs, compute, cache_root=cache_root)
    elapsed = {"context_lookup_wall_sec": round(time.perf_counter() - begin_wall, 6),
               "context_lookup_cpu_sec": round(time.process_time() - begin_cpu, 6),
               "total_wall_sec": round(time.perf_counter() - total_wall, 6),
               "total_cpu_sec": round(time.process_time() - total_cpu, 6),
               "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    anchor_truth = defaultdict(set)
    for oid, anchor in anchors.items():
        if truth.get(oid):
            anchor_truth[anchor].add(truth[oid])
    link_metrics = []
    for link in context["cross_camera_links"]:
        left, right = anchor_truth[link["source_anchor"]], anchor_truth[link["reference_anchor"]]
        link_metrics.append({"source_anchor": link["source_anchor"], "reference_anchor": link["reference_anchor"],
                             "source_labels": sorted(left), "reference_labels": sorted(right),
                             "correct": bool(len(left) == len(right) == 1 and left == right),
                             "support_count": len(link["support"]), "confidence": link["confidence"]})
    local = json.loads((sample / "identity_eval.json").read_text())
    covered = {r["observation_id"] for link in context["cross_camera_links"] for row in link["support"]
               for r in (next(x for x in obs if x["observation_id"] == row["source_observation"]),
                         next(x for x in obs if x["observation_id"] == row["reference_observation"]))}
    baseline_confirmed = {r["observation_id"] for cam in local["cameras"].values() for r in cam["rows"]
                          if r["predicted_identity"] and r["truth_identity"]}
    additional = {oid for oid in covered if oid not in baseline_confirmed and truth.get(oid)}
    result = {"scope": "read-only 04B real SpaceJam images, 20 unique stills: 12 microsequence and 12 coverage, four shared at t=200",
              "cache_hit": hit, "timing": elapsed, "fresh_detector_calls": 0,
              "baseline_04b": {"coverage_people": "20/30", "confident_identity_occurrences": local["confident_labeled_associations"],
                               "labeled_occurrences": 24, "cross_camera_links": 0,
                               "inference_sec_per_frame": .0805},
              "contextual": {"provisional_cross_camera_links": len(link_metrics),
                             "confident_cross_camera_links": sum(row["confidence"] >= .65 for row in link_metrics),
                             "manually_checked_link_details": link_metrics,
                             "provisional_covered_occurrences": len(additional),
                             "additional_observation_ids": sorted(additional),
                             "wrong_fusions": sum(not row["correct"] for row in link_metrics)},
              "calibrations": {key: {k: v for k, v in value.items() if k != "homography"}
                               for key, value in context["calibrations"].items()},
              "stage_map_cache_sha256": hashlib.sha256(json.dumps(context,sort_keys=True).encode()).hexdigest(),
              "stage_map_path": str(cache_root / "musician_evidence"),
              "stage_selection_used": context["validated_for_stage"]}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--sample", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--cache-root", type=Path, required=True)
    a = p.parse_args()
    print(json.dumps(run(a.sample, a.output, a.cache_root), indent=2))

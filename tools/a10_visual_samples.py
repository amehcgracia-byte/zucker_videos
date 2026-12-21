"""Render short A09/A10 Stage-plan windows from registered originals.

The input project/plan and media are read-only. Outputs and scratch live under
the supplied local destination. A10 plan should be generated independently.
"""
from __future__ import annotations

import argparse
import copy
import json
import subprocess
import time
from pathlib import Path

from core.project import Project
from core.stages import export

WINDOWS = (
    ("close_360", .5, 2.5),
    ("flat_alternative", 35.0, 37.0),
    ("camera_transition", 43.5, 47.5),
    ("repeated_composition", 121.0, 125.0),
    ("framing_transition", 138.5, 142.5),
)


def _slice(segment: dict, start: float, end: float) -> dict:
    result = copy.deepcopy(segment)
    offset = start - float(segment["master_start_sec"])
    speed = float(segment.get("playback_speed") or 1.0)
    result["master_start_sec"] = start
    result["clip_start_sec"] = float(segment["clip_start_sec"]) + offset * speed
    result["duration_sec"] = end - start
    for field in ("motion", "spherical_shot"):
        profile = result.get(field)
        if profile:
            profile["continuity_offset_sec"] = float(profile.get("continuity_offset_sec") or 0) + offset
            profile["continuity_duration_sec"] = float(profile.get("continuity_duration_sec") or segment["duration_sec"])
    return result


def _pieces(plan: list[dict], start: float, end: float) -> list[dict]:
    pieces = []
    for segment in plan:
        left = max(start, float(segment["master_start_sec"]))
        right = min(end, float(segment["master_start_sec"]) + float(segment["duration_sec"]))
        if right - left > 1 / 30:
            pieces.append(_slice(segment, left, right))
    if not pieces or abs(sum(s["duration_sec"] for s in pieces) - (end - start)) > 1 / 60:
        raise ValueError("selected window is not completely covered")
    return pieces


def _run(command: list[str], *, timeout: int = 180) -> None:
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"media command failed ({result.returncode}): {result.stderr[-500:]}")


def main(project_path: Path, a09_path: Path, a10_path: Path,
         proxy_path: Path, a09_mp4: Path, destination: Path,
         labels: set[str] | None = None,
         versions: set[str] | None = None) -> list[dict]:
    project_data = json.loads(project_path.read_text())
    a09 = json.loads(a09_path.read_text())["segments"]
    a10 = json.loads(a10_path.read_text())["segments"]
    if not proxy_path.is_file() or not a09_mp4.is_file():
        raise FileNotFoundError("registered reference media unavailable")
    destination.mkdir(parents=True, exist_ok=True)
    project = Project(destination / "scratch_project", project_data)
    project.ensure_dirs()

    # Reuse the exact completed A09 export proxy. This isolated test never
    # regenerates a full-length intermediate or writes on the source drive.
    def existing_proxy(_project, source_info, _segment, _progress=None):
        if not _segment.get("spherical_shot"):
            return source_info, False
        info = dict(source_info)
        info["source_path"] = info["proxy_path"] = str(proxy_path)
        info["probe"] = {**(source_info.get("probe") or {}), "projection": "equirect",
                         "width": 3840, "height": 1920, "bit_depth": 8, "hdr": False,
                         "video_codec": "h264"}
        info["paired_path"] = None
        return info, True

    export._spherical_export_source_info = existing_proxy
    export._watermark_path = lambda: None
    plan_start = float(a09[0]["master_start_sec"])
    results = []
    for label, relative_start, relative_end in WINDOWS:
        if labels is not None and label not in labels:
            continue
        start, end = plan_start + relative_start, plan_start + relative_end
        info = {"label": label, "relative_interval_sec": [relative_start, relative_end],
                "duration_sec": relative_end - relative_start, "versions": {}}
        for version, plan in (("a09", a09), ("a10", a10)):
            if versions is not None and version not in versions:
                continue
            pieces = _pieces(plan, start, end)
            part_paths = []
            began = time.perf_counter()
            source_decisions = []
            for index, piece in enumerate(pieces):
                output = destination / f"{label}_{version}_part{index:02d}.mp4"
                source_decision = (export._spherical_source_decision(
                    project, export._segment_source_info(project, piece), piece)
                    if piece.get("spherical_shot") else "flat_original")
                rendered_from = export._render_segment(project, piece, "", output,
                                                       "youtube", 18_000_000, {}, {}, force_cpu=True)
                part_paths.append(output)
                source_decisions.append({"camera_id": piece.get("camera_id"),
                                         "source_decision": source_decision,
                                         "rendered_from": rendered_from,
                                         "duration_sec": round(float(piece["duration_sec"]), 6),
                                         "movement": (piece.get("spherical_shot") or piece.get("motion") or {}).get("movement") or "hold"})
            concat_file = destination / f"{label}_{version}.concat.txt"
            concat_file.write_text("".join(f"file '{part.resolve()}'\n" for part in part_paths))
            video = destination / f"{label}_{version}_video.mp4"
            _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                  "-f", "concat", "-safe", "0", "-i", str(concat_file),
                  "-c", "copy", str(video)])
            final = destination / f"{label}_{version}.mp4"
            _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                  "-i", str(video), "-ss", f"{relative_start:.6f}", "-t", f"{relative_end-relative_start:.6f}",
                  "-i", str(a09_mp4), "-map", "0:v:0", "-map", "1:a:0",
                  "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", str(final)])
            info["versions"][version] = {"filename": final.name, "render_sec": round(time.perf_counter() - began, 3),
                                         "segments": source_decisions, "bytes": final.stat().st_size}
            for temporary in (*part_paths, concat_file, video):
                temporary.unlink(missing_ok=True)
        results.append(info)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("project", "a09_plan", "a10_plan", "proxy", "a09_mp4", "output"):
        parser.add_argument("--" + key.replace("_", "-"), type=Path, required=True)
    parser.add_argument("--labels", nargs="*")
    parser.add_argument("--versions", nargs="*", choices=("a09", "a10"))
    args = parser.parse_args()
    result = main(args.project, args.a09_plan, args.a10_plan,
                  args.proxy, args.a09_mp4, args.output,
                  set(args.labels) if args.labels is not None else None,
                  set(args.versions) if args.versions is not None else None)
    manifest = args.output / "visual_manifest.json"
    previous = json.loads(manifest.read_text()) if manifest.is_file() and (args.labels is not None or args.versions is not None) else []
    merged = {row["label"]: row for row in previous}
    for row in result:
        old = merged.get(row["label"], {"versions": {}})
        merged[row["label"]] = {**row, "versions": {**old["versions"], **row["versions"]}}
    ordered = [merged[label] for label, _, _ in WINDOWS if label in merged]
    manifest.write_text(json.dumps(ordered, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2, sort_keys=True))

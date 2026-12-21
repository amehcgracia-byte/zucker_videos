"""Render tiny, matched original/proxy 360 samples from a read-only A09 plan."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from pathlib import Path

from core.spherical_view import spherical_view_filter

SAMPLE_INDICES = (0, 4, 24)  # portrait, wide, second portrait
SAMPLE_SEC = 2.0


def render_sample(source: Path, shot: dict, start: float, target: Path) -> dict:
    vf = spherical_view_filter(
        "equirect", float(shot.get("yaw") or 0), float(shot.get("pitch") or 0),
        float(shot.get("fov") or 95), str(shot.get("type") or ""),
        width=1920, height=1080, projection_preset=shot.get("projection_preset"),
        roll=float(shot.get("roll") or 0), projection_control=shot.get("projection_control"),
    ) + ",fps=30,format=yuv420p"
    command = ["/usr/bin/time", "-l", "ffmpeg", "-y", "-hide_banner", "-nostdin",
               "-loglevel", "error", "-threads", "2", "-filter_threads", "2",
               "-ss", f"{start:.6f}", "-i", str(source), "-t", f"{SAMPLE_SEC:.3f}",
               "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
               "-pix_fmt", "yuv420p", "-r", "30", "-movflags", "+faststart", str(target)]
    began = time.perf_counter()
    result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    if result.returncode or not target.is_file():
        target.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed ({result.returncode}): {result.stderr[-500:]}")
    rss = re.search(r"(\d+)\s+maximum resident set size", result.stderr)
    return {"wall_sec": round(time.perf_counter() - began, 3),
            "max_rss_bytes": int(rss.group(1)) if rss else None,
            "bytes": target.stat().st_size, "filename": target.name}


def compare(first: Path, second: Path) -> dict:
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
               "-i", str(first), "-i", str(second),
               "-filter_complex", "[0:v][1:v]ssim", "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f"ssim failed ({result.returncode})")
    values = re.findall(r"All:([0-9.]+)", result.stderr)
    return {"ssim": float(values[-1]) if values else None}


def main(plan_path: Path, proxy_path: Path, output_dir: Path) -> list[dict]:
    plan = json.loads(plan_path.read_text())["segments"]
    if not proxy_path.is_file():
        raise FileNotFoundError("existing spherical export proxy is unavailable")
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for index in SAMPLE_INDICES:
        segment = plan[index]
        shot = segment["spherical_shot"]
        if shot.get("runtime_motion_enabled") or shot.get("movement"):
            raise ValueError("expected a static 360 shot")
        original = Path(segment["source_path"])
        if not original.is_file():
            raise FileNotFoundError("registered original is unavailable")
        start = float(segment["clip_start_sec"]) + min(1.0, float(segment["duration_sec"]) / 4)
        prefix = f"static_{index+1:03d}"
        pair = {}
        for label, source in (("original", original), ("proxy", proxy_path)):
            pair[label] = render_sample(source, shot, start, output_dir / f"{prefix}_{label}.mp4")
        row = {"shot_number": index + 1, "source_start_sec": round(start, 6),
               "sample_sec": SAMPLE_SEC, "shot_type": shot.get("type"),
               "fov": shot.get("fov"), "output": {"width": 1920, "height": 1080,
               "fps": 30, "codec": "libx264", "preset": "veryfast", "crf": 18},
               **pair, **compare(output_dir / pair["original"]["filename"],
                               output_dir / pair["proxy"]["filename"])}
        rows.append(row)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--proxy", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    results = main(args.plan, args.proxy, args.output)
    (args.output / "quality_pairs.json").write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
    print(json.dumps(results, indent=2, sort_keys=True))

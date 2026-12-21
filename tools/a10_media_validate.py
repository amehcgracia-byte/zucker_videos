"""Inspect bounded A09/A10 comparison clips without touching source projects."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=120)


def inspect(path: Path, expected_duration: float) -> dict:
    probe = _run(["ffprobe", "-v", "error", "-show_streams", "-show_format",
                  "-of", "json", str(path)])
    if probe.returncode:
        raise RuntimeError(probe.stderr[-300:])
    info = json.loads(probe.stdout)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    audio = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    duration = float(info["format"]["duration"])
    decode = _run(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(path),
                   "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"])
    black = _run(["ffmpeg", "-hide_banner", "-v", "info", "-nostdin", "-i", str(path),
                  "-vf", "blackdetect=d=0.10:pix_th=0.02:pic_th=0.98",
                  "-an", "-f", "null", "-"])
    volume = _run(["ffmpeg", "-hide_banner", "-v", "info", "-nostdin", "-i", str(path),
                   "-vn", "-af", "volumedetect", "-f", "null", "-"])
    max_volume = re.search(r"max_volume:\s*(-?[\d.]+) dB", volume.stderr)
    black_intervals = re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", black.stderr)
    checks = {
        "duration": abs(duration - expected_duration) <= 0.15,
        "resolution": bool(video and video.get("width") == 1920 and video.get("height") == 1080),
        "video_stream": bool(video), "audio_stream": bool(audio),
        "decode": decode.returncode == 0 and not decode.stderr.strip(),
        "not_silent": bool(max_volume and float(max_volume.group(1)) > -70),
        "no_black_interval": not black_intervals,
    }
    return {"file": path.name, "duration_sec": duration,
            "resolution": [video.get("width"), video.get("height")] if video else None,
            "video_codec": video.get("codec_name") if video else None,
            "audio_codec": audio.get("codec_name") if audio else None,
            "max_audio_db": float(max_volume.group(1)) if max_volume else None,
            "black_intervals": black_intervals, "checks": checks,
            "pass": all(checks.values())}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = json.loads(args.manifest.read_text())
    results = [inspect(args.manifest.parent / row["versions"][version]["filename"],
                       float(row["duration_sec"]))
               for row in rows for version in ("a09", "a10")]
    args.output.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
    print(f"validated {sum(row['pass'] for row in results)}/{len(results)} short clips")
    if not all(row["pass"] for row in results):
        raise SystemExit(1)

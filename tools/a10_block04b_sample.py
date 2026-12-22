"""Extract a small read-only, synchronized SpaceJam reference sample."""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path


def extract(plan_path: Path, output: Path) -> dict:
    plan = json.loads(plan_path.read_text())
    sources = {}
    for row in plan["segments"]:
        path = str(row["source_path"])
        sources.setdefault(path, float(row["master_start_sec"]) - float(row["clip_start_sec"]))
    if len(sources) != 4:
        raise ValueError("expected four registered SpaceJam cameras")
    targets = (200.0, 201.0, 202.0, 450.0, 690.0)
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    for index, (path, offset) in enumerate(sources.items()):
        camera = "360" if "360" in Path(path).parent.name else f"flat{index}"
        for target in targets:
            source_sec = target - offset
            if source_sec < 0:
                raise ValueError("sample precedes source")
            image = output / f"t{int(target):04d}_{camera}.jpg"
            filters = ("v360=input=equirect:output=flat:yaw=170:pitch=-18:h_fov=95:w=640:h=360"
                       if camera == "360" else
                       "scale=640:360:force_original_aspect_ratio=decrease,"
                       "pad=640:360:(ow-iw)/2:(oh-ih)/2")
            if not image.is_file():
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                                "-ss", f"{source_sec:.6f}", "-i", path, "-frames:v", "1", "-vf", filters,
                                "-q:v", "2", str(image)], check=True, timeout=60)
            rows.append({"camera": camera, "target_sec": target, "source_sec": round(source_sec, 6),
                         "image": image.name, "source_path": path})
    manifest = {"method": "one rectilinear frame at five synchronized edit times per original camera; 200-202 s form a short tracking sequence",
                "spherical_view": {"yaw": 170, "pitch": -18, "fov": 95}, "rows": rows}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(len(extract(args.plan, args.output)["rows"]))

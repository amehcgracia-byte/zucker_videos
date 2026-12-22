"""End-to-end local/Owner-checkpoint proof with an in-memory R2 client."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.project import create_project, load_project
from core.stage_map_a10 import VERSION, load_or_compute_context


def run(portal_checkout: Path, output: Path) -> dict:
    sys.path[:0] = [str(portal_checkout), str(portal_checkout / "tests")]
    from test_r2_workspace_lifecycle import setup
    from urano.r2_private_s3 import PrivateR2S3Storage

    with tempfile.TemporaryDirectory() as temporary:
        root = (Path(temporary) / "owner").resolve()
        storage = setup(root)
        folder = root / "Projects" / "test.zuckervid"
        project = create_project("Test", str(folder))
        calls = []

        def compute():
            calls.append(1)
            return {"version": VERSION, "validated_for_stage": False,
                    "observations": [], "cross_camera_links": []}

        inputs = {"source_content": "fixture", "model": 1}
        _, first_hit = load_or_compute_context(inputs, compute, cache_root=root / "Cache", project=project)
        reference = project.data["settings"]["analysis"]["a10_stage_map"]
        profile = Path(reference["path"])
        checkpoint = storage.checkpoint_workspace(idle=lambda: True)
        catalogued = str(profile.relative_to(root)) in storage._catalogue()["files"]
        locally_retained = profile.is_file()
        profile.unlink()
        cold = PrivateR2S3Storage(storage._client, "private-bucket").bind_workspace(
            root, str(uuid.UUID(hex=storage._workspace)))
        hydrate = cold.hydrate_workspace([folder])
        _, second_hit = load_or_compute_context(inputs, compute, cache_root=root / "Cache",
                                                project=load_project(str(folder)))
        result = {"first_cache_hit": first_hit, "after_restore_cache_hit": second_hit,
                  "analysis_executions": len(calls), "profile_catalogued": catalogued,
                  "profile_retained_after_checkpoint": locally_retained,
                  "checkpoint_files": checkpoint["files"], "restored_files": hydrate["files"],
                  "production_r2_accessed": False}
        assert result["profile_catalogued"] and result["after_restore_cache_hit"]
        assert result["analysis_executions"] == 1 and result["restored_files"] == 1
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--portal-checkout", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    print(json.dumps(run(arguments.portal_checkout, arguments.output), indent=2))

"""Exercise the existing Owner R2 catalogue with an in-memory client only."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import uuid
from pathlib import Path


def run(r2_checkout: Path, context_file: Path, output: Path) -> dict:
    sys.path[:0] = [str(r2_checkout), str(r2_checkout / "tests")]
    from test_r2_workspace_lifecycle import setup
    from urano.r2_private_s3 import PrivateR2S3Storage

    source = context_file.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        root = Path(temporary) / "owner"
        storage = setup(root)
        profile = root / "Cache" / "musician_evidence" / f"stage-map-{digest[:32]}.json"
        profile.parent.mkdir(parents=True)
        profile.write_bytes(source)
        project = root / "Projects" / "test.zuckervid"
        project.mkdir(parents=True)
        # Independent fixture: no original project or private Owner files.
        (project / "project.json").write_text(json.dumps({"stage_map_ref": str(profile)}))
        checkpoint = storage.checkpoint_workspace(idle=lambda: True, evict=False)
        uncatalogued = str(profile.relative_to(root)) not in storage._catalogue()["files"]
        receipt = storage.archive_workspace_media(profile)
        profile.unlink()
        cold = PrivateR2S3Storage(storage._client, "private-bucket").bind_workspace(
            root, str(uuid.UUID(hex=storage._workspace)))
        restored = cold.hydrate_workspace([project])
        identical = profile.is_file() and hashlib.sha256(profile.read_bytes()).hexdigest() == digest
        result = {"mock_only": True, "checkpoint": checkpoint, "json_uncatalogued_by_checkpoint": uncatalogued,
                  "explicit_archive_sha256": receipt["sha256"], "hydrate": restored,
                  "identical_restore": identical, "original_sha256": digest,
                  "production_r2_accessed": False}
        assert uncatalogued and identical and receipt["sha256"] == digest
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--r2-checkout", type=Path, required=True)
    parser.add_argument("--context", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.r2_checkout, args.context, args.output), indent=2))

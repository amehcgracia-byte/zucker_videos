import json

import pytest

from core.coverage_guard import CoverageInvariantError, assert_all_dropbox_videos_used, reel_capacity_warning
from core.project import create_project


def _project(tmp_path, *, used_second=True):
    first = tmp_path / "first.mp4"
    second = tmp_path / "iphone.mp4"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    project = create_project("coverage", str(tmp_path / "coverage.zuckervid"))
    project.data["inputs"]["videos"] = [{"path": str(first.resolve())}, {"path": str(second.resolve())}]
    segments = [{"source_path": str(first.resolve()), "duration_sec": 4.0}]
    if used_second:
        segments.append({"source_path": str(second.resolve()), "duration_sec": 4.0})
    plan = {
        "segments": segments,
        "clip_diagnostics": [
            {
                "source_path": str(second.resolve()),
                "confidence": 4.932,
                "threshold": 6.0,
                "low_confidence": True,
                "unstable_sync": True,
                "verification": {"delta_sec": 310.102},
            }
        ],
        "excluded_clips": [
            {
                "diagnostic": {"source_path": str(second.resolve())},
                "reason": "unstable sync (310102 ms between checks)",
            }
        ],
    }
    (project.artifacts_dir / "edit_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    return project


def test_all_registered_videos_must_have_a_segment(tmp_path):
    with pytest.raises(CoverageInvariantError, match="iphone.mp4.*310.102s"):
        assert_all_dropbox_videos_used(_project(tmp_path, used_second=False))


def test_all_registered_videos_used_passes(tmp_path):
    assert_all_dropbox_videos_used(_project(tmp_path, used_second=True))


def test_sync_only_gap_can_be_explicitly_allowed(tmp_path):
    project = _project(tmp_path, used_second=False)
    assert_all_dropbox_videos_used(project, allow_sync_missing=True)


def test_non_sync_gap_cannot_be_allowed(tmp_path):
    project = _project(tmp_path, used_second=False)
    plan = json.loads((project.artifacts_dir / "edit_plan.json").read_text(encoding="utf-8"))
    plan["clip_diagnostics"] = [{"source_path": str((tmp_path / "iphone.mp4").resolve())}]
    plan["excluded_clips"] = []
    (project.artifacts_dir / "edit_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(CoverageInvariantError):
        assert_all_dropbox_videos_used(project, allow_sync_missing=True)


def test_reel_allows_only_physically_impossible_source_shortfall(tmp_path):
    project = _project(tmp_path, used_second=False)
    plan = json.loads((project.artifacts_dir / "edit_plan.json").read_text(encoding="utf-8"))
    plan["platform"] = "reel"
    plan["segments"] = plan["segments"][:1]
    (project.artifacts_dir / "edit_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    assert reel_capacity_warning(project)
    assert_all_dropbox_videos_used(project)


def test_reel_still_blocks_omission_when_there_are_enough_slots(tmp_path):
    project = _project(tmp_path, used_second=False)
    plan = json.loads((project.artifacts_dir / "edit_plan.json").read_text(encoding="utf-8"))
    plan["platform"] = "reel"
    plan["segments"] = plan["segments"] * 2
    (project.artifacts_dir / "edit_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(CoverageInvariantError):
        assert_all_dropbox_videos_used(project)


def test_unused_filler_video_does_not_block_export(tmp_path, monkeypatch):
    # Regression: a filler marked "not synced" is absent from sync_map/edit_plan
    # whenever cameras cover the whole song; that must not block the render.
    monkeypatch.setenv("ZUCKER_DATA_ROOT", str(tmp_path / "data"))
    project = _project(tmp_path, used_second=False)
    project.data["settings"].setdefault("edit", {})["fillers"] = [project.data["inputs"]["videos"][1]["path"]]
    assert_all_dropbox_videos_used(project)


def test_reviewed_photo_does_not_block_reel_but_unreviewed_photo_does(tmp_path):
    project = _project(tmp_path, used_second=False)
    photo = project.data["inputs"]["videos"][1]
    photo["media_kind"] = "photo"
    path = project.artifacts_dir / "edit_plan.json"
    plan = json.loads(path.read_text())
    plan.update(platform="reel", segments=plan["segments"] * 2, review_omitted_photos=[])
    path.write_text(json.dumps(plan))
    with pytest.raises(CoverageInvariantError):
        assert_all_dropbox_videos_used(project)
    plan["review_omitted_photos"] = [photo["path"]]
    path.write_text(json.dumps(plan))
    assert_all_dropbox_videos_used(project)
    photo["media_kind"] = "video"
    with pytest.raises(CoverageInvariantError):
        assert_all_dropbox_videos_used(project)
    photo["media_kind"] = "photo"
    plan["platform"] = "youtube"
    path.write_text(json.dumps(plan))
    with pytest.raises(CoverageInvariantError):
        assert_all_dropbox_videos_used(project)


def test_legacy_photo_swap_requires_successful_current_slot(tmp_path):
    project = _project(tmp_path, used_second=False)
    first, second = project.data["inputs"]["videos"]
    second["media_kind"] = "photo"
    path = project.artifacts_dir / "edit_plan.json"
    plan = json.loads(path.read_text())
    plan.update(platform="reel", segments=plan["segments"] * 2)
    path.write_text(json.dumps(plan))
    history = {"0": [first["path"] + "|0.000000", second["path"] + "|0.0"]}
    wizard = project.data["settings"].setdefault("wizard", {})
    wizard["review_exclusions"] = history
    with pytest.raises(CoverageInvariantError):
        assert_all_dropbox_videos_used(project)
    wizard["review_attempts"] = history
    assert_all_dropbox_videos_used(project)
    plan["review_omitted_photos"] = []
    path.write_text(json.dumps(plan))
    with pytest.raises(CoverageInvariantError):
        assert_all_dropbox_videos_used(project)

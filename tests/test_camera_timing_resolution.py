import json
import shutil
import subprocess

import pytest


def test_start_requires_pending_camera_resolution_before_building(tmp_path, monkeypatch):
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    from core.project import create_project
    from server.api import create_app
    app = create_app()
    state = app.config["ZUCKER_STATE"]
    project = create_project("Timing", str(tmp_path / "timing.zuckervid"))
    camera, master = str(tmp_path / "silent.mp4"), str(tmp_path / "master.wav")
    project.data["inputs"].update(videos=[{"path": camera}], master={"path": master})
    project.data["stages"]["sync"]["status"] = "done"
    artifact = project.artifacts_dir / "sync_map.json"
    artifact.write_text(json.dumps({"clips": {"silent": {"source_path": camera, "unstable_sync": True,
                                                         "confidence": 0, "low_confidence": True}}}))
    state.project = project
    monkeypatch.setattr(state.wizard, "start", lambda **_: pytest.fail("Started an invalid edit"))
    result = app.test_client().post("/api/v1/wizard/start", json={"project_id": str(project.folder),
        "platform": "youtube", "master": master, "videos": [camera]})
    assert result.status_code == 409
    assert result.json["error"]["code"] == "camera_sync_required"
    assert result.json["cameras"] == [{"filename": "silent.mp4", "clip_id": "silent"}]


def test_comparing_real_registered_frames_does_not_confirm_timing(tmp_path,monkeypatch):
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    executable = shutil.which("ffmpeg")
    if not executable:
        pytest.skip("FFmpeg unavailable")
    from core.project import create_project, file_record
    from core.stages.sync import clip_id_for_record
    from server.camera_sync import compare_camera_frames
    candidate, reference = tmp_path / "silent.mp4", tmp_path / "reference.mp4"
    subprocess.run([executable, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:duration=4",
                    "-threads", "1", "-c:v", "libx264", str(candidate)], check=True, capture_output=True)
    shutil.copyfile(candidate, reference)
    project = create_project("Compare", str(tmp_path / "compare.zuckervid"))
    records = [file_record(str(path)) for path in (candidate, reference)]
    project.data["inputs"]["videos"] = records
    ids = [clip_id_for_record(record) for record in records]
    assert ids[0] != ids[1]
    artifact = project.artifacts_dir / "sync_map.json"
    artifact.write_text(json.dumps({"clips": {
        ids[0]: {"source_path": str(candidate), "unstable_sync": True, "low_confidence": True},
        ids[1]: {"source_path": str(reference), "offset_sec": 12.5}}}))
    before = artifact.read_bytes()
    frames = compare_camera_frames(project, *ids, 1, 2)
    assert frames["master_sec"] == 14.5
    assert frames["timing_confirmed"] is False
    assert frames["candidate"]["image"].startswith("data:image/jpeg;base64,")
    assert frames["candidate"]["image"] != frames["reference"]["image"]
    assert artifact.read_bytes() == before
    with pytest.raises(ValueError):
        compare_camera_frames(project, *ids, 100, 2)
    with pytest.raises(ValueError):
        compare_camera_frames(project, ids[1], ids[0], 1, 2)
    with pytest.raises(KeyError):
        compare_camera_frames(project, "foreign", ids[1], 1, 2)

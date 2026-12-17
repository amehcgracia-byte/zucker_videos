import numpy as np
import pytest
from server.camera_sync import match_profiles, recording_time
from server.camera_sync import detect_fixed_camera


def test_visual_sync_requires_unique_agreeing_landmarks():
    rng = np.random.default_rng(47)
    reference = rng.random((1200, 4))
    clip = reference[150:950] * [1.2, .8, 1.4, .6] + .3
    result = match_profiles(clip, reference)
    assert result is not None
    assert result["offset_sec"] == 75
    assert len(result["landmarks"]) == 3


def test_constant_or_unrelated_visual_sequences_are_not_synchronized():
    assert match_profiles(np.ones((400, 4)), np.ones((800, 4))) is None
    rng = np.random.default_rng(18)
    assert match_profiles(rng.random((400, 4)), rng.random((800, 4))) is None


def test_disagreeing_visual_landmarks_remain_unverified():
    rng = np.random.default_rng(22)
    reference = rng.random((1200, 4))
    clip = reference[150:950].copy()
    clip[-200:] = reference[800:1000]
    assert match_profiles(clip, reference) is None


def test_recording_clock_uses_original_metadata_not_copy_time(monkeypatch):
    monkeypatch.setattr("server.camera_sync.ffprobe", lambda _: {
        "format": {"tags": {"creation_time": "2026-12-05T18:00:00Z"}}})
    assert recording_time({"path": "camera.mp4"}) == 1796493600


@pytest.mark.parametrize("moving", [False, True])
def test_fixed_camera_detection_tracks_background_not_a_filename(monkeypatch, moving):
    import cv2
    rng = np.random.default_rng(82)
    image = rng.integers(0, 255, (180, 320, 3), dtype=np.uint8)

    class Video:
        calls = 0
        def set(self, *_): pass
        def read(self):
            self.calls += 1
            return True, np.roll(image, 12 if moving and self.calls % 2 == 0 else 0, axis=1)
        def release(self): pass

    monkeypatch.setattr(cv2, "VideoCapture", lambda _: Video())
    assert detect_fixed_camera("camera.mp4", 600)["fixed"] is (not moving)



def test_confirmed_silent_camera_is_eligible_without_faking_audio():
    from server.camera_sync import accept_verified_timing
    from core.stages.cut import _exclusion_reason
    clip = {"no_audio": True, "low_confidence": True, "unstable_sync": True,
            "manual_override": True, "valid_video": True}
    accept_verified_timing(clip, method="manual_visual_anchor")
    assert clip["source_audio_missing"] is True
    assert clip["no_audio"] is False
    assert _exclusion_reason(clip, allow_unsynced=False, allow_unstable=False) is None


def test_recovery_persists_verified_timing_and_keeps_unmatched_camera(tmp_path, monkeypatch):
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    import json
    from core.project import create_project
    from server.camera_sync import recover_project_cameras
    project = create_project("Silent", str(tmp_path / "silent.zuckervid"))
    source = str(tmp_path / "silent.mp4")
    project.data["inputs"]["videos"] = [{"path": source}]
    artifact = project.artifacts_dir / "sync_map.json"
    clip = {"path": source, "source_path": source, "no_audio": True,
            "low_confidence": True, "offset_sec": 0., "duration_sec": 40}
    artifact.write_text(json.dumps({"clips": {"silent": clip}}))
    monkeypatch.setattr("server.camera_sync.recover_camera_sync", lambda *args: None)
    recover_project_cameras(project, lambda *_: None)
    saved = json.loads(artifact.read_text())["clips"]["silent"]
    assert saved["sync_pending"] is True
    assert saved["no_audio"] is True
    assert project.data["inputs"]["videos"] == [{"path": source}]
    monkeypatch.setattr("server.camera_sync.recover_camera_sync", lambda *args: {
        "offset_sec": 12.25, "non_audio_sync_verified": True, "sync_method": "visual_lighting"})
    recover_project_cameras(project, lambda *_: None)
    saved = json.loads(artifact.read_text())["clips"]["silent"]
    assert saved["offset_sec"] == 12.25 and saved["source_audio_missing"] is True
    assert saved["no_audio"] is False and saved["low_confidence"] is False


def test_camera_timecode_uses_video_frame_rate_and_rejects_unsupported_clock(monkeypatch):
    from server.camera_sync import recording_timecode
    metadata = {"streams": [{"codec_type": "video", "avg_frame_rate": "25/1",
                              "tags": {"timecode": "09:22:29:24"}}]}
    monkeypatch.setattr("server.camera_sync.ffprobe", lambda _: metadata)
    assert recording_timecode({"path": "camera.mp4"}) == 9 * 3600 + 22 * 60 + 29 + 24 / 25
    metadata["streams"][0]["tags"]["timecode"] = "09:22:29;24"
    assert recording_timecode({"path": "camera.mp4"}) is None

"""The actual full-shot editor preview must show the authored CFR30 frames."""
import pytest
import wave
from types import SimpleNamespace
from test_jm_exact_frame_seek import frame_source, decoded_indices
from core import review_previews
from core.ffmpeg import ffprobe
from core.stages.export import _frame_normalized_segments


@pytest.mark.parametrize("start,count", [(62, 7), (95, 1)])
def test_full_stage_preview_matches_original_frame_window(frame_source, start, count):
    source, project = frame_source
    project.data["settings"]["wizard"] = {"platform": "youtube"}
    master = source.with_suffix(".wav")
    with wave.open(str(master), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x01\x00" * 16000)
    project.data["inputs"]["master"] = {"path": str(master)}
    segment = _frame_normalized_segments([{
        "source_path": str(source), "clip_path": str(source),
        "clip_start_sec": start / 30, "duration_sec": count / 30,
        "master_start_sec": 0, "review_full_shot": True,
    }])[0]
    output = review_previews.render_preview(project, 0, segment)
    assert decoded_indices(output) == list(range(start, start + count))
    streams = ffprobe(str(output))["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    assert abs(float(video["duration"]) - count / 30) < 1e-5
    assert abs(float(video["duration"]) - float(audio["duration"])) <= 1 / 30


@pytest.mark.parametrize("changes,probe,platform", [
    ({"review_full_shot": False}, {"cfr": True, "fps": 30}, "youtube"),
    ({}, {"cfr": False, "fps": 30}, "youtube"),
    ({}, {"cfr": True, "fps": 24}, "youtube"),
    ({}, {}, "youtube"),
    ({"playback_speed": 1.5}, {"cfr": True, "fps": 30}, "youtube"),
    ({"spherical_shot": {"type": "static"}}, {"cfr": True, "fps": 30}, "youtube"),
    ({"projection": "equirect"}, {"cfr": True, "fps": 30}, "youtube"),
    ({"review_canvas": "reel"}, {"cfr": True, "fps": 30}, "youtube"),
    ({}, {"cfr": True, "fps": 30}, "reel"),
    ({"clip_start_sec": 2.067}, {"cfr": True, "fps": 30}, "youtube"),
])
def test_unqualified_preview_keeps_existing_path(changes, probe, platform):
    source = "/fixture/camera.mp4"
    project = SimpleNamespace(data={"settings": {"wizard": {"platform": platform}},
                                   "inputs": {"videos": [{"path": source, "probe": probe}]}})
    segment = {"source_path": source, "clip_start_sec": 62 / 30,
               "duration_sec": 7 / 30, "review_full_shot": True, **changes}
    assert review_previews._flat_full_shot_window(project, segment) is None


def test_preview_cache_identity_uses_registered_probe_without_probing(tmp_path, monkeypatch):
    from core.stages import export
    monkeypatch.setattr(export, "ffprobe", lambda *_: pytest.fail("Cache identity must not probe media"))
    source = "/fixture/camera.mp4"
    probe = {"cfr": True, "fps": 30}
    project = SimpleNamespace(cache_dir=tmp_path, data={
        "settings": {"wizard": {"platform": "youtube"}},
        "inputs": {"videos": [{"path": source, "probe": probe}]}})
    segment = {"source_path": source, "clip_start_sec": 62 / 30,
               "duration_sec": 7 / 30, "review_full_shot": True}
    exact = review_previews.preview_path(project, 0, segment)
    probe["cfr"] = False
    assert exact != review_previews.preview_path(project, 0, segment)

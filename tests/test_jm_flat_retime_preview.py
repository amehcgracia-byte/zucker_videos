"""Flat Stage retime parity, with actual source barcode frames and audio."""
import hashlib
import wave
import pytest
from test_jm_exact_frame_seek import frame_source, decoded_indices
from core import review_previews
from core.ffmpeg import ffprobe
from core.stages import export

@pytest.mark.parametrize("speed", [0.5, 2.0])
def test_retime_preview_matches_sampled_export_and_master(frame_source, tmp_path, speed):
    source, project = frame_source
    project.data["settings"]["wizard"] = {"platform":"youtube"}
    master=tmp_path/"master.wav"
    with wave.open(str(master),"wb") as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(8000);f.writeframes(b"\x01\x00"*24000)
    project.data["inputs"]["master"]={"path":str(master)}
    source_hash=hashlib.sha256(source.read_bytes()).hexdigest()
    shot=export._frame_normalized_segments([{
        "source_path":str(source),"clip_path":str(source),"clip_start_sec":0.0,
        "master_start_sec":0.0,"duration_sec":1.0,"playback_speed":speed,
    }])[0]
    shot["review_full_shot"]=True
    normal={**shot,"playback_speed":1.0}
    assert review_previews.preview_path(project,0,shot)!=review_previews.preview_path(project,0,normal)
    preview=review_previews.render_preview(project,0,shot)
    target=tmp_path/"export.mp4"
    assert export._render_segment(project,shot,"",target,"youtube",2_000_000,{}, {},force_cpu=True)=="original"
    p,e=decoded_indices(preview),decoded_indices(target)
    assert len(e)==30 and len(p)==15
    assert p==e[::2],(p,e[::2])
    streams=ffprobe(str(preview))["streams"]
    v=next(s for s in streams if s["codec_type"]=="video")
    a=next(s for s in streams if s["codec_type"]=="audio")
    assert abs(float(v["duration"])-1.0)<=1/30
    assert abs(float(a["duration"])-1.0)<=1/30
    assert hashlib.sha256(source.read_bytes()).hexdigest()==source_hash

def test_other_layouts_are_not_claimed_by_flat_stage_retime(frame_source):
    source,p=frame_source
    p.data["settings"]["wizard"]={"platform":"youtube"}
    shot={"source_path":str(source),"playback_speed":2.0}
    assert review_previews._flat_stage_preview_speed(p,shot)==2.0
    for changes in ({"projection":"equirect"},{"spherical_shot":{"type":"static"}},{"review_canvas":"reel"}):
        assert review_previews._flat_stage_preview_speed(p,{**shot,**changes})==1.0
    p.data["settings"]["wizard"]["platform"]="reel"
    assert review_previews._flat_stage_preview_speed(p,shot)==1.0

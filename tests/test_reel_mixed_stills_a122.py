"""Reuse the existing Push planner for typed stills and videos."""
import pytest
from core.stages.edit import _reel_promo_plan_pass
from core.stages.export import _motion_filter

def plan(duration, sources, single=False):
    return _reel_promo_plan_pass(
        {"platform":"reel", "window":{"start_sec":0,"duration_sec":duration},
         "sources":sources,"single_source_reel":single},
        {"tempo":120,"beats_sec":[n/2 for n in range(1,int(duration*2))]},
        {"wizard":{"reel_duration_sec":duration,"smart_loop":False}},
        None,check_damage=False)

@pytest.mark.parametrize("duration",[20,30,60])
def test_mixed_reel_same_slots(duration):
    sources=[{"path":"/tmp/still.jpg","media_kind":"photo"},
             {"path":"/tmp/clip.mp4","duration_sec":90},
             {"path":"/tmp/other.png","media_kind":"photo"}]
    result=plan(duration,sources)
    segments=result["segments"]
    assert {s["source_path"] for s in segments}=={s["path"] for s in sources}
    assert abs(sum(s["duration_sec"] for s in segments)-duration)<.001
    assert all(s["clip_start_sec"]==0 and "motion" not in s and s["motion_enabled"] is True
               for s in segments if s.get("media_kind")=="photo")
    assert all(_motion_filter(s, "reel", s["duration_sec"]) for s in segments if s.get("media_kind")=="photo")
    assert any(s.get("media_kind")!="photo" for s in segments)

def test_one_photo_holds_entire_reel():
    result=plan(30,[{"path":"/tmp/still.jpg","media_kind":"photo"}],single=True)
    assert len(result["segments"])==1
    assert result["segments"][0]["duration_sec"]==30
    assert result["segments"][0]["clip_start_sec"]==0
    shot=result["segments"][0]
    assert shot["motion_enabled"] is True
    assert "zoompan=" in _motion_filter(shot, "reel", 30)
    assert _motion_filter(dict(shot, motion_enabled=False), "reel", 30) is None

def test_original_video_continuous_unchanged():
    result=plan(30,[{"path":"/tmp/clip.mp4","duration_sec":60}],single=True)
    assert len(result["segments"])==1
    assert result["segments"][0]["duration_sec"]==30
    assert result["segments"][0]["single_source_continuous"]
    assert "motion_enabled" not in result["segments"][0]

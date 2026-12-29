import pytest
from server.api import _audio_trim_from_body
from core.stages.cut import _selected_window
from core.stages.edit import _reel_promo_plan_pass

def test_locked_phrase_overrides_auto_and_target():
    trim=_audio_trim_from_body(dict(platform='reel',locked_loop=True,trim_start_sec=.929,trim_end_sec=17.229))
    wizard={'platform':'reel','audio_trim':trim,'reel_duration_sec':30}
    window=_selected_window([],None,{'master_duration_sec':100},wizard)
    plan=_reel_promo_plan_pass({'platform':'reel','window':window,'sources':[{'path':'/tmp/photo.jpg','media_kind':'photo'}]},
        {'tempo':120,'beats_sec':[i/2 for i in range(1,40)],'loop_candidate':{'start_sec':5,'duration_sec':20}},
        {'wizard':wizard},None,check_damage=False)
    assert plan['master_window_start_sec']==pytest.approx(.929)
    assert plan['master_window_end_sec']==pytest.approx(17.229)
    assert plan['smart_loop']['selection']=='explicit'
    assert sum(s['duration_sec'] for s in plan['segments'])==pytest.approx(16.3)

@pytest.mark.parametrize('a,b',[(None,10),(0,0),(0,61),(-1,5),(0,float('inf'))])
def test_invalid_locked_phrase(a,b):
    with pytest.raises(ValueError):_audio_trim_from_body(dict(platform='reel',locked_loop=True,trim_start_sec=a,trim_end_sec=b))

def test_locked_phrase_cannot_be_silently_clipped():
    wizard={'platform':'reel','audio_trim':{'start_sec':9,'end_sec':12,'locked_loop':True}}
    with pytest.raises(ValueError):_selected_window([],None,{'master_duration_sec':10},wizard)

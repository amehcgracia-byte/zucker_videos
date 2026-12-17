import numpy as np
from server.visual_motion_sync import coarse_alignment, consensus, fine_alignment, motion_features


def test_global_motion_alignment_is_unique_and_handles_different_view_scales():
    rng = np.random.default_rng(120)
    reference = rng.random((1800, 5))
    candidate = reference[220:1500] * np.array([.8, 1.3, .7, 1.1, 1.4]) + .4
    result = coarse_alignment(candidate, reference)
    assert result and result['offset_sec'] == 110
    assert result['margin'] > .5
    assert coarse_alignment(candidate, reference, expected_offset=-400) is None


def test_stationary_repetitive_and_unrelated_motion_is_not_an_alignment():
    assert coarse_alignment(np.ones((800, 5)), np.ones((1600, 5))) is None
    phase = np.arange(1600) / 2
    periodic = np.column_stack([np.sin(phase + column) for column in range(5)])
    assert coarse_alignment(periodic[100:900], periodic) is None
    rng = np.random.default_rng(991)
    assert coarse_alignment(rng.random((800, 5)), rng.random((1600, 5))) is None


def test_motion_descriptor_is_invariant_to_exposure_and_stationary_colour():
    rng = np.random.default_rng(119)
    frames = rng.integers(0, 180, (100, 14, 24, 3)).astype(float)
    changed = frames * .6 + 30
    assert np.allclose(motion_features(frames, 25), motion_features(changed, 25), rtol=2e-5, atol=2e-5)


def test_fine_verification_recovers_frame_offset():
    rng = np.random.default_rng(82)
    reference = rng.random((500, 5))
    candidate = reference[40:340] * np.array([1.4, .7, 1.2, .8, 1.1]) + .1
    result = fine_alignment(candidate, reference)
    assert result and result['offset_sec'] == 1.6
    assert result['score'] > .99


def test_separated_landmarks_agree_and_an_outlier_does_not_change_timing():
    good = [{'clip_sec':at, 'offset_sec':offset, 'score':.8} for at,offset in [(100,12.0),(400,12.04),(700,12.0)]]
    result = consensus(good + [{'clip_sec':500,'offset_sec':13.,'score':.99}], 800)
    assert result and result['offset_sec'] == 12
    assert len(result['landmarks']) == 3
    assert consensus([dict(row, offset_sec=index) for index,row in enumerate(good)], 800) is None
    assert consensus([dict(row, clip_sec=index) for index,row in enumerate(good)], 800) is None


def test_recording_clock_is_checked_before_unrestricted_motion(monkeypatch):
    from server import camera_sync,visual_motion_sync
    record={'path':'silent.mp4'};reference={'path':'reference.mp4'}
    clips={'reference':{'clip_id':'reference','source_path':'reference.mp4','offset_sec':3.2}}
    monkeypatch.setattr(camera_sync,'recording_time',lambda item:100 if item is record else 87)
    monkeypatch.setattr(camera_sync,'recording_timecode',lambda _:None)
    monkeypatch.setattr(visual_motion_sync,'sample_profile',lambda *args,**kwargs:np.ones((100,5)))
    monkeypatch.setattr('core.stages.base.file_signature',lambda path:{'path':path})
    calls=[]
    def align(a,b,expected=None):
        calls.append(expected)
        return {'offset_sec':13,'overlap_start':0,'overlap_end':100}
    monkeypatch.setattr(visual_motion_sync,'coarse_alignment',align)
    monkeypatch.setattr(visual_motion_sync,'verify_alignment',lambda *args:{'offset_sec':13,'landmarks':[]})
    result=camera_sync.recover_camera_sync(record,clips,[record,reference],'.')
    assert calls==[13]
    assert result['sync_method']=='recording_clock_motion_verified'
    assert result['offset_sec']==16.2
    assert result['non_audio_sync_verified']

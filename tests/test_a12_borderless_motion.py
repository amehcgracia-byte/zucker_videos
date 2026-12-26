import subprocess

import pytest
from core.ffmpeg import tool_status
from core.stages import export
from core.fixed_camera_moves import HORIZONTAL_MOVES, VERTICAL_MOVES

def recipe(axis):
    movement=sorted(HORIZONTAL_MOVES if axis=='x' else VERTICAL_MOVES)[0]
    return {"type":"ken_burns","movement":movement,"zoom_start":1.,"zoom_end":1.,
            "pan_x_start":.15 if axis=='x' else .5,"pan_x_end":.85 if axis=='x' else .5,
            "pan_y_start":.15 if axis=='y' else .5,"pan_y_end":.85 if axis=='y' else .5,
            "target_x":.64,"target_y":.42,"enforce_top_edge":True}

@pytest.mark.parametrize('size',['320x240','240x320','320x180'])
@pytest.mark.parametrize('axis',['x','y'])
def test_animated_crop_has_no_black_border(size, axis):
    segment={'motion':recipe(axis)}
    motion=export._motion_filter(segment,'youtube',.5)
    assert motion and "1.100000" in motion
    base=export._moving_camera_base_filter('youtube',segment,motion)
    assert 'pad=' not in base
    assert 'force_original_aspect_ratio=increase' in base
    # Exercise the actual FFmpeg geometry at reduced working dimensions.
    graph=(base+','+motion).replace('3840:2160','320:180').replace('1920x1080','160x90')
    raw=subprocess.check_output([tool_status()['ffmpeg_path'],'-v','error','-f','lavfi','-i',
        f'color=white:s={size}:r=30:d=0.5','-vf',graph,'-pix_fmt','gray','-f','rawvideo','-'])
    assert len(raw)==15*160*90 and min(raw)>220

def test_preserves_explicit_static_and_spherical_geometry():
    assert 'pad=' in export._moving_camera_base_filter('youtube',{},None)
    assert 'pad=' in export._moving_camera_base_filter('youtube',{'spherical_shot':{'yaw':0}},'zoompan=z=1')
    assert export._motion_filter({'motion':recipe('x'),'motion_enabled':False},'youtube',1) is None

def test_external_lanes_allow_three_flat_and_never_overlap_360():
    from concurrent.futures import ThreadPoolExecutor
    import threading,time
    lanes=export._ExternalRenderLanes();abort=threading.Event();active=set();maximum=[0]
    mutex=threading.Lock();barrier=threading.Barrier(3)
    def task(i):
        heavy=i>=3
        with lanes.admit(heavy,abort):
            with mutex:
                if heavy:assert not active
                else:assert not any(j>=3 for j in active)
                active.add(i);maximum[0]=max(maximum[0],len(active))
            if not heavy:barrier.wait(timeout=3)
            time.sleep(.03)
            with mutex:active.remove(i)
    with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(task,range(6)))
    assert maximum[0]==3

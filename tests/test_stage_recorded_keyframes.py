"""Recorded camera moves reuse the existing native/export curve contract."""
import copy,json
import pytest
from core.project import create_project,atomic_write_json,load_project
from server.api import create_app
from server.edit_timeline import validated_shot_keyframes

CURVE=[{'t':0.,'yaw':350.,'pitch':-4.,'fov':70.},
       {'t':2.,'yaw':10.,'pitch':2.,'fov':80.}]

@pytest.mark.parametrize('invalid',[
    [],CURVE[:1],[CURVE[0],{**CURVE[1],'t':0}],
    [CURVE[0],{**CURVE[1],'t':3}],
    [CURVE[0],{**CURVE[1],'fov':float('nan')}],
    [CURVE[0],{**CURVE[1],'yaw':150}],
    [{**CURVE[0],'t':.1},CURVE[1]],
    [CURVE[0],{**CURVE[1],'path':'/etc/passwd'}],
])
def test_reject_invalid_curve(invalid):
    with pytest.raises(ValueError):validated_shot_keyframes(invalid,2)

def test_curve_saved_per_shot_and_restored(tmp_path,monkeypatch):
    import server.edit_timeline as module
    from core.stages import cut
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    monkeypatch.setattr(module,'duration',lambda _:20)
    p=create_project('Curve',str(tmp_path/'Curve.zuckervid'))
    source={'path':str(tmp_path/'sphere.mp4'),'source_path':str(tmp_path/'sphere.mp4'),'filename':'sphere','duration_sec':20,'clip_start_sec':0}
    monkeypatch.setattr(cut,'load_coverage',lambda _:{'sources':[source],'platform':'youtube'})
    pose={'type':'singer','yaw':350.,'pitch':-4.,'fov':70.,'projection_preset':'linear'}
    segment={'clip_path':source['path'],'source_path':source['path'],'clip_start_sec':1,'duration_sec':2.,'master_start_sec':0.,'spherical_shot':pose,'projection':'equirect'}
    original={'platform':'youtube','segments':[segment,{**copy.deepcopy(segment),'master_start_sec':2,'clip_start_sec':3}]}
    atomic_write_json(p.artifacts_dir/'edit_plan.json',original)
    c=create_app(str(p.folder),dev=True).test_client()
    doc=c.get('/api/v1/edit/shot?index=0').json
    response=c.patch('/api/v1/edit/shot',json={'project_id':str(p.folder),'revision':doc['revision'],'index':0,'choice':0,'edit_component':'framing','apply_to_source':False,'movement':True,'motion_keyframes':CURVE})
    assert response.status_code==200,response.json
    saved=json.loads((p.artifacts_dir/'edit_plan.json').read_text())
    assert saved['segments'][1]==original['segments'][1]
    shot=saved['segments'][0]['spherical_shot']
    assert shot['type']=='recorded_move' and shot['curve']==CURVE
    reopened=create_app(str(load_project(p.folder).folder),dev=True).test_client()
    assert reopened.get('/api/v1/edit/shot?index=0').json['pose']['curve']==CURVE
    from core.stages.export import _recorded_curve_sampler
    sample=_recorded_curve_sampler(shot)
    assert sample is not None
    middle=sample(1.)
    assert abs((middle[0]+180)%360-180)<.01
    # A rejected edit must not partially overwrite either the shot or neighbours.
    previous=(p.artifacts_dir/'edit_plan.json').read_bytes()
    doc=reopened.get('/api/v1/edit/shot?index=0').json
    rejected=reopened.patch('/api/v1/edit/shot',json={'project_id':str(p.folder),'revision':doc['revision'],'index':0,'choice':0,'edit_component':'framing','apply_to_source':False,'movement':True,'motion_keyframes':[CURVE[0],{**CURVE[1],'t':3}]})
    assert rejected.status_code==400
    assert (p.artifacts_dir/'edit_plan.json').read_bytes()==previous
    # Wide authored POVs retain their projection and FOV when panned.
    saved['segments'][0]['spherical_shot']={'type':'wide','yaw':10.,'pitch':0.,'fov':170.,'projection_preset':'ultrawide'}
    atomic_write_json(p.artifacts_dir/'edit_plan.json',saved)
    doc=reopened.get('/api/v1/edit/shot?index=0').json
    wide=reopened.patch('/api/v1/edit/shot',json={'project_id':str(p.folder),'revision':doc['revision'],'index':0,'choice':0,'edit_component':'framing','apply_to_source':False,'movement':False,'yaw':20,'pitch':0,'fov':170})
    assert wide.status_code==200,wide.json
    wide_pose=reopened.get('/api/v1/edit/shot?index=0').json['pose']
    assert wide_pose['projection_preset']=='ultrawide' and wide_pose['fov']==170


def test_ui_rounded_endpoint_and_wide_recorded_fov():
    assert validated_shot_keyframes(CURVE,2.-1e-14)==CURVE
    wide=[{**frame,'fov':170} for frame in CURVE]
    assert validated_shot_keyframes(wide,2.,'ultrawide')==wide
    with pytest.raises(ValueError):validated_shot_keyframes(wide,2.,'linear')

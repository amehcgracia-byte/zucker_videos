"""Regression for the real JM shot-9 camera switch, with independent ingest evidence."""
import copy
import json
import pytest
from core.project import create_project, atomic_write_json
from core.stages.edit import (bind_segment_source, _camera_id, validate_plan_camera_source_consistency,
                              recover_legacy_reel_identities, load_edit_plan)
from core.stages.cut import _selectable_reel_clips

A='0d59775ded024fdda7ed8410118a7058'
B='32a8148979804d02b6242fe6d7750591'
def sources():
 return [dict(path=f'/Uploads/{A}/VID_20261102.small.mp4',source_path=f'/Uploads/{A}/VID_20261102.small.mp4',filename='VID_20261102.small.mp4',duration_sec=400),
         dict(path=f'/Uploads/{B}/FILE 2026-11-07 03:02:20.small.mp4',source_path=f'/Uploads/{B}/FILE 2026-11-07 03:02:20.small.mp4',filename='FILE 2026-11-07 03:02:20.small.mp4',duration_sec=400)]

def test_real_segment_9_camera_choice_replaces_identity_and_preserves_other_shots(tmp_path,monkeypatch):
 import server.edit_timeline as module
 from core.stages import cut
 from server.api import create_app
 monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
 monkeypatch.setattr(module,'duration',lambda _:400)
 pool=sources();monkeypatch.setattr(cut,'load_coverage',lambda _:{'sources':pool,'platform':'reel'})
 p=create_project('Identity regression',str(tmp_path/'case.zuckervid'))
 p.data['inputs']['videos']=[dict(path=s['path']) for s in pool];p.save()
 shot=dict(clip_path=pool[0]['path'],source_path=pool[0]['path'],filename=pool[0]['filename'],camera_id=A,clip_start_sec=1,master_start_sec=0,duration_sec=1.666667)
 plan={'platform':'reel','segments':[dict(shot,master_start_sec=i*1.666667) for i in range(18)]}
 atomic_write_json(p.artifacts_dir/'edit_plan.json',plan)
 c=create_app(str(p.folder),dev=True).test_client();doc=c.get('/api/v1/edit/shot?index=9').json
 response=c.patch('/api/v1/edit/shot',json=dict(project_id=str(p.folder),revision=doc['revision'],index=9,choice=1))
 assert response.status_code==200,response.json
 saved=json.loads((p.artifacts_dir/'edit_plan.json').read_text())
 selected=saved['segments'][9]
 assert selected['source_path']==pool[1]['source_path']
 assert selected['camera_id']==_camera_id(pool[1]) and selected['camera_id'] not in (A,B)
 assert selected['source_id']==pool[1]['source_path']
 for i,s in enumerate(saved['segments']):
  if i!=9:assert s==plan['segments'][i]
 for key in ('duration_sec','master_start_sec'):assert selected[key]==plan['segments'][9][key]
 # Legacy neighbouring UUID labels are independently recoverable, without changing paths or cuts.
 restored=load_edit_plan(p);validate_plan_camera_source_consistency(restored,sources=pool)
 assert (p.artifacts_dir/'edit_plan.json').exists()
 # Saving a movement on an un-swapped legacy shot must also remain usable.
 doc=c.get('/api/v1/edit/shot?index=0').json
 response=c.patch('/api/v1/edit/shot',json=dict(project_id=str(p.folder),revision=doc['revision'],index=0,choice=0,edit_component='movement',movement=False))
 assert response.status_code==200,response.json
 fresh=json.loads((p.artifacts_dir/'edit_plan.json').read_text())
 assert fresh['segments'][0]['source_path']==plan['segments'][0]['source_path']
 assert fresh['segments'][0]['camera_id']==_camera_id(pool[0])


def test_forged_pair_and_bound_wrong_camera_are_rejected():
 pool=sources();s=bind_segment_source(dict(source_path=pool[1]['source_path'],clip_path=pool[1]['path']),pool[1])
 validate_plan_camera_source_consistency({'segments':[s]},sources=pool)
 for invalid in (dict(s,camera_id=_camera_id(pool[0])),dict(s,clip_path=pool[0]['path']),dict(s,source_id=pool[0]['source_path'])):
  with pytest.raises(ValueError,match='mismatch'):validate_plan_camera_source_consistency({'segments':[invalid]},sources=pool)


def test_legacy_recovery_requires_unambiguous_registered_pair():
 pool=sources();legacy=dict(source_path=pool[1]['source_path'],clip_path=pool[1]['path'],camera_id=A,duration_sec=2,master_start_sec=12,manual_view=True)
 plan={'platform':'reel','segments':[legacy]};before=copy.deepcopy(plan)
 recover_legacy_reel_identities(plan,pool)
 assert plan['segments'][0]['source_id']==pool[1]['source_path']
 for key in ('source_path','clip_path','duration_sec','master_start_sec','manual_view'):assert plan['segments'][0][key]==before['segments'][0][key]
 assert before['segments'][0]['camera_id']==A
 for invalid in (dict(legacy,clip_path=pool[0]['path']),dict(legacy,camera_id='iphone')):
  with pytest.raises(ValueError):recover_legacy_reel_identities({'platform':'reel','segments':[invalid]},pool)


def test_explicit_camera_metadata_is_preserved(tmp_path,monkeypatch):
 from core.stages import cut
 p=create_project('metadata',str(tmp_path/'meta.zuckervid'))
 record=dict(path='/Uploads/abc/C0001.mp4',normalized={'path':'/Cache/c0001.mp4'},probe={'duration':20},camera_id='sony-a',camera_model='Sony A7',camera_name='Rear')
 p.data['inputs']['videos']=[record]
 monkeypatch.setattr(cut,'record_is_usable_camera_video',lambda _:True)
 selected=_selectable_reel_clips(p)['clips'][0]
 assert selected['camera_id']=='sony-a' and selected['camera_model']=='Sony A7'
 segment=bind_segment_source(dict(source_path=record['path'],clip_path=selected['path']),selected)
 validate_plan_camera_source_consistency({'segments':[segment]},sources=[dict(selected)])

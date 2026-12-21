import copy,json
import numpy as np

from core.project import create_project
from server.automatic_director import refine,repeated_cycle,crop_score,_movement,_automatic_zoom_limit,_quality_safe_view


def test_automatic_closeup_uses_registered_original_pixel_budget(tmp_path):
    p=create_project('Pixel budget',str(tmp_path/'budget.zuckervid'))
    original=str(tmp_path/'original.mp4');proxy=str(tmp_path/'small.mp4')
    p.data['inputs']['videos']=[{'path':original,'normalized':{'path':proxy},'probe':{'width':1440,'height':1080}}]
    limit=_automatic_zoom_limit(p,{'path':proxy,'probe':{'width':640,'height':360}})
    assert 1.3<limit<1.32
    named={'flat_framing':{'zoom':6.,'x':.4,'y':.3},'subject':'Sax','evidence':'human_named_view'}
    automatic=_quality_safe_view(named,limit)
    assert automatic['flat_framing']['zoom']==limit
    assert automatic['requested_zoom']==6.
    assert named['flat_framing']['zoom']==6.  # authored view remains intact


def test_recognizes_short_repeating_sequences_without_forcing_camera_turns():
    assert repeated_cycle(['a','b','c','a','b'],'c')
    assert repeated_cycle(['a','b','a'],'b')
    assert not repeated_cycle(['a','b','c','a','b'],'a')


def test_dark_clipped_and_blank_views_lose_to_usable_detail():
    rng=np.random.default_rng(8);valid=rng.integers(30,210,(3,90,160,3),dtype=np.uint8)
    f={'zoom':1,'x':.5,'y':.5};good=crop_score(valid,f)
    assert good['score']>crop_score(np.zeros_like(valid),f)['score']
    assert good['score']>crop_score(np.full_like(valid,255),f)['score']


def test_existing_native_motion_really_has_horizontal_and_vertical_families():
    from core.stages.export import _motion_filter
    from core.stages.edit import _valid_motion_recipe
    view={'flat_framing':{'zoom':1.,'x':.5,'y':.5},'subject':'general'}
    for x,y,name in [(.9,.5,'pan_right_center'),(.1,.5,'pan_left_center'),(.5,.1,'pan_up_center'),(.5,.9,'pan_down_center')]:
        s={'master_start_sec':20,'source_path':'camera'}
        actual=_movement(s,view,{'energy':.7,'visual':{'focus_x':x,'focus_y':y}},None)
        assert actual==name and _valid_motion_recipe(s['motion'])
        assert 'flat_framing' not in s
        assert 'zoompan' in _motion_filter(s,'youtube',4)


def test_tail_only_keeps_every_human_edit_and_timing_and_disambiguates_sources(tmp_path,monkeypatch):
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    p=create_project('Director',str(tmp_path/'director.zuckervid'))
    paths=[str(tmp_path/(name+'.mp4')) for name in ['MAH001','MAH002','C001']]
    for path in paths:open(path,'wb').write(b'video')
    p.data['inputs']['videos']=[{'path':path} for path in paths]
    sources=[{'path':path,'source_path':path,'confidence':10,'duration_sec':100,'offset_sec':0} for path in paths]
    shots=[{'master_start_sec':i*4.,'duration_sec':4.,'clip_start_sec':i*4.,'source_path':paths[i%3],'clip_path':paths[i%3],
            'manual_view':i==4,'flat_framing':{'zoom':1.8,'x':.4,'y':.3},'music_energy':.6} for i in range(15)]
    baseline=copy.deepcopy(shots)
    rng=np.random.default_rng(91);frames=rng.integers(40,210,(3,90,160,3),dtype=np.uint8)
    plan=refine(p,{'platform':'youtube','segments':shots},{'sources':sources},{},lambda *args:frames)
    assert plan['segments'][:5]==baseline[:5]
    assert [(s['master_start_sec'],s['duration_sec']) for s in plan['segments']]==[(s['master_start_sec'],s['duration_sec']) for s in baseline]
    assert len({s['source_path'] for s in plan['segments'][5:]})==3
    assert all(s.get('automatic_direction',{}).get('source_identity')==s['source_path'] for s in plan['segments'][5:])
    assert all((s.get('flat_framing') or {}).get('zoom',1)<=1.3 for s in plan['segments'][5:])
    assert shots==baseline


def test_a10_refinement_checks_geometry_after_replacing_flat_view(tmp_path, monkeypatch):
    monkeypatch.setenv('ZUCKER_DATA_ROOT', str(tmp_path/'data'))
    p=create_project('A10 geometry', str(tmp_path/'geometry.zuckervid'))
    path=str(tmp_path/'camera.mp4');open(path,'wb').write(b'video')
    p.data['inputs']['videos']=[{'path':path,'probe':{'width':1920,'height':1080}}]
    p.data['settings']['edit']['camera_types']={path:'fixed'}
    sources=[{'path':path,'source_path':path,'confidence':10,'duration_sec':30,
              'offset_sec':0,'probe':{'width':1920,'height':1080}}]
    shots=[{'master_start_sec':i*4.,'duration_sec':4.,'clip_start_sec':i*4.,
            'source_path':path,'clip_path':path} for i in range(3)]
    frames=np.random.default_rng(17).integers(40,210,(3,90,160,3),dtype=np.uint8)
    plan=refine(p,{'platform':'youtube','director_policy':'a10','segments':shots},
                {'sources':sources},{},lambda *args:frames,start_index=0)
    assert len(plan['segments'])==3
    assert all(s['geometry_validation']['safe'] for s in plan['segments'])
    assert [(s['master_start_sec'],s['duration_sec']) for s in plan['segments']]==[(s['master_start_sec'],s['duration_sec']) for s in shots]


def test_better_visual_evidence_wins_over_diversity_when_other_view_is_unusable():
    from server.automatic_director import choose
    options=[{'source':p,'visual':{'score':score,'activity':0},'view':{'flat_framing':{},'subject':'general'},'at':10} for p,score in [('good',.9),('bad',.1)]]
    assert choose(options,['good']*10,[],{'phrase':False})['source']=='good'


def test_trusted_tail_apply_cannot_erase_human_edits_and_retains_native_motion(tmp_path,monkeypatch):
    from core.project import atomic_write_json
    from server.api import create_app
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    import server.edit_timeline as timeline
    monkeypatch.setattr(timeline,'duration',lambda _:100)
    p=create_project('Protected',str(tmp_path/'protected.zuckervid'))
    path=str(tmp_path/'camera.mp4');open(path,'wb').write(b'video')
    p.data['inputs']['videos']=[{'path':path}]
    p.data['settings']['edit']['camera_types']={path:'fixed'};p.save()
    shots=[{'master_start_sec':i*4.,'duration_sec':4.,'clip_start_sec':i*4.,'source_path':path,'clip_path':path,'manual_view':i==1} for i in range(4)]
    atomic_write_json(p.artifacts_dir/'edit_plan.json',{'platform':'youtube','segments':shots})
    from core.stages import cut
    monkeypatch.setattr(cut,'load_coverage',lambda _: {'sources':[]})
    client=create_app(str(p.folder),dev=True).test_client()
    doc=client.get('/api/v1/edit/shot?index=2').json
    body={'project_id':str(p.folder),'revision':doc['revision'],'index':0,'choice':0,'edit_component':'framing','apply_to_source':False,'automatic_edit':True,'movement':True,'flat_framing':{'zoom':1,'x':.5,'y':.5}}
    assert client.patch('/api/v1/edit/shot',json=body).status_code==409
    segment={};_movement(segment,{'flat_framing':{'zoom':1,'x':.5,'y':.5},'subject':'general'},{'energy':.8,'visual':{'focus_x':.9,'focus_y':.5}},None)
    body.update(index=2,camera_motion=segment['motion'])
    response=client.patch('/api/v1/edit/shot',json=body);assert response.status_code==200,response.json
    actual=json.loads((p.artifacts_dir/'edit_plan.json').read_text())['segments']
    assert actual[:2]==shots[:2] and actual[3]==shots[3]
    assert actual[2]['motion']==segment['motion'] and actual[2]['manual_view'] is False
    history=[json.loads(line) for line in (p.artifacts_dir/'show_decisions.jsonl').read_text().splitlines()]
    assert history[-1]['method']=='automatic'
    body.update(revision=response.json['revision'],camera_motion={**segment['motion'],'pan_x_start':float('nan')})
    assert client.patch('/api/v1/edit/shot',json=body).status_code==400


def test_visible_hand_activity_can_propose_an_instrument_detail_without_naming_it():
    from server.automatic_director import action_details
    frames=np.full((3,90,160,3),70,dtype=np.uint8)
    frames[1,60:80,100:125]=180
    details=action_details(frames)
    assert details and details[0]['flat_framing']['x']>.55
    assert details[0]['flat_framing']['y']>.65
    assert details[0]['subject']=='performance detail'
    assert not action_details(np.full_like(frames,70))


def test_draft_preview_keeps_saved_plan_and_musician_views_unchanged(tmp_path,monkeypatch):
    from core.project import atomic_write_json
    from server.api import create_app
    import server.edit_timeline as timeline
    import core.review_previews as previews
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    monkeypatch.setattr(timeline,'duration',lambda _:100)
    p=create_project('Draft',str(tmp_path/'draft.zuckervid'))
    video=tmp_path/'camera.mp4';video.touch()
    p.data['inputs']['videos']=[{'path':str(video)}]
    p.data['settings']['edit']['camera_types']={str(video):'fixed'};p.save()
    shot={'master_start_sec':0.,'duration_sec':4.,'clip_start_sec':0.,'source_path':str(video),'clip_path':str(video)}
    path=p.artifacts_dir/'edit_plan.json';atomic_write_json(path,{'platform':'youtube','segments':[shot]})
    from core.stages import cut
    monkeypatch.setattr(cut,'load_coverage',lambda _: {'sources':[]})
    output=tmp_path/'preview.mp4';output.write_bytes(b'preview')
    monkeypatch.setattr(previews,'render_preview',lambda *args:output)
    client=create_app(str(p.folder),dev=True).test_client()
    doc=client.get('/api/v1/edit/shot?index=0').json
    saved={f:f.read_bytes() for f in (path,p.folder/'project.json')}
    response=client.post('/api/v1/edit/shot/preview',json={'project_id':str(p.folder),'revision':doc['revision'],'index':0,'choice':0,'edit_component':'framing','movement':False,'flat_framing':{'zoom':1.8,'x':.4,'y':.4},'remember_musician':'Piano'})
    assert response.status_code==200,response.json
    assert all(f.read_bytes()==content for f,content in saved.items())
    assert not (p.artifacts_dir/'show_decisions.jsonl').exists()
    assert client.get('/api/v1/edit/shot?index=0').json['revision']==doc['revision']

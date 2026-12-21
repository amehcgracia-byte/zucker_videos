import json
import threading

from core.project import create_project
from server.api import create_app

PAGE='12345678-1234-1234-1234-123456789abc'


def test_automatic_recovery_is_scoped_cancellable_and_preserves_saved_plan(tmp_path,monkeypatch):
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    app=create_app();state=app.config['ZUCKER_STATE']
    project=create_project('Automatic',str(tmp_path/'automatic.zuckervid'))
    source=str(tmp_path/'silent.mp4');project.data['inputs']['videos']=[{'path':source}]
    for stage in ['ingest','sync','cut','edit']:project.data['stages'][stage]['status']='done'
    sync=project.artifacts_dir/'sync_map.json'
    sync.write_text(json.dumps({'clips':{'silent':{'clip_id':'silent','source_path':source,'path':source,
        'no_audio':True,'low_confidence':True,'unstable_sync':True,'confidence':0,'offset_sec':0}}}))
    plan=project.artifacts_dir/'edit_plan.json';plan.write_bytes(b'{"segments":[{"saved":true}]}')
    before=plan.read_bytes();state.project=project
    started=threading.Event();release=threading.Event()
    def recover(*args):
        started.set();assert release.wait(5)
        return {'offset_sec':-.82,'non_audio_sync_verified':True,'sync_method':'visual_motion_verified',
                'visual_verification':{'max_deviation_sec':.04}}
    monkeypatch.setattr('server.camera_sync.recover_camera_sync',recover)
    client=app.test_client();body={'project_id':str(project.folder),'page_id':PAGE}
    assert client.post('/api/v1/wizard/recover-sync',json={**body,'project_id':str(tmp_path/'foreign')}).status_code==409
    assert client.post('/api/v1/wizard/recover-sync',json={**body,'page_id':'invalid'}).status_code==400
    assert client.post('/api/v1/wizard/recover-sync',json=body).status_code==202
    assert started.wait(3)
    job=state.wizard._job
    assert client.post('/api/v1/wizard/recover-sync',json=body).status_code==202
    assert state.wizard._job is job
    assert client.post('/api/v1/wizard/recover-sync',json={**body,'page_id':'87654321-1234-1234-1234-123456789abc'}).status_code==409
    assert client.post('/api/v1/stages/sync/anchor',json={'project_id':str(project.folder),'clip_id':'silent','master_sec':1,'clip_sec':1}).status_code==409
    release.set();state.wizard._thread.join(timeout=5)
    assert not state.wizard._thread.is_alive()
    result=client.get('/api/v1/wizard/status').json
    assert result['status']=='waiting_choice',result
    clip=json.loads(sync.read_text())['clips']['silent']
    assert clip['offset_sec']==-.82 and clip['non_audio_sync_verified']
    assert clip.get('manual_override') is not True
    assert not clip['no_audio'] and not clip['unstable_sync']
    assert project.data['stages']['cut']['status']=='stale'
    assert plan.read_bytes()==before
    assert job.project_lock is None


def test_insufficient_visual_evidence_stays_pending_without_faking_sync(tmp_path,monkeypatch):
    monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
    app=create_app();state=app.config['ZUCKER_STATE']
    project=create_project('Pending',str(tmp_path/'pending.zuckervid'))
    source=str(tmp_path/'silent.mp4');project.data['inputs']['videos']=[{'path':source}]
    sync=project.artifacts_dir/'sync_map.json'
    sync.write_text(json.dumps({'clips':{'silent':{'source_path':source,'no_audio':True,'low_confidence':True,'offset_sec':0}}}))
    state.project=project
    monkeypatch.setattr('server.camera_sync.recover_camera_sync',lambda *args:None)
    response=app.test_client().post('/api/v1/wizard/recover-sync',json={'project_id':str(project.folder),'page_id':PAGE})
    assert response.status_code==202
    state.wizard._thread.join(timeout=5)
    assert state.wizard.status()['status']=='waiting_sync'
    assert state.wizard.status()['error'] is None
    assert json.loads(sync.read_text())['clips']['silent']['no_audio']

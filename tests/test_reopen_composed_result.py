import json
from core.project import create_project,atomic_write_json
from server import api
from server.wizard import WizardRunner,WizardJob


def test_reopening_serves_persisted_caption_export_not_stale_completed_job(tmp_path,monkeypatch):
 monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
 p=create_project('Reopen captions',str(tmp_path/'data/Projects/Reopen.zuckervid'))
 p.exports_dir.mkdir(parents=True,exist_ok=True)
 final=p.exports_dir/'final_composed-captions.mp4';final.write_bytes(b'final captioned bytes')
 stale=p.exports_dir/'previous-clean.mp4'
 manifest=p.artifacts_dir/'export_manifest.json';atomic_write_json(manifest,{'exports':[{'path':str(final),'platform':'reel'}]})
 p.data['stages']['export'].update(status='done',outputs={'export_manifest':str(manifest)});p.save()
 runner=WizardRunner();runner._job=WizardJob(id='old',status='done',project_path=str(p.folder),result={'path':str(stale)})
 monkeypatch.setattr(api,'WizardRunner',lambda:runner)
 c=api.create_app(str(p.folder),dev=True).test_client()
 assert c.get('/api/v1/wizard/result').status_code==404
 r=c.post('/api/v1/wizard/projects/open',json={'path':str(p.folder)});assert r.status_code==200,r.data
 assert c.get('/api/v1/wizard/result').data==final.read_bytes()
 assert c.get('/api/v1/wizard/status').json['result']['path']==str(final)
 runner._job=WizardJob(id='active',status='running',project_path=str(p.folder))
 assert c.post('/api/v1/wizard/projects/open',json={'path':str(p.folder)}).status_code==409
 assert runner._job.id=='active'


def test_fresh_runner_resumes_saved_review_and_rejects_active_work(tmp_path,monkeypatch):
 from unittest.mock import MagicMock
 from server import wizard
 p=create_project('Saved shots',str(tmp_path/'saved.zuckervid'))
 p.data['stages']['edit']['status']='done';p.save()
 atomic_write_json(p.artifacts_dir/'edit_plan.json',{'segments':[{'clip_path':'fixture.mp4','duration_sec':2}]})
 thread=MagicMock();thread.is_alive.return_value=False
 monkeypatch.setattr(wizard.threading,'Thread',lambda **kwargs:thread)
 runner=WizardRunner();job=runner.render_review(p)
 assert job.status=='waiting_review' and job.project_path==str(p.folder)
 thread.start.assert_called_once()
 runner.reset()
 runner._job=WizardJob(id='busy',status='running')
 try:runner.render_review(p)
 except RuntimeError:pass
 else:raise AssertionError('Active work accepted')
 assert runner._job.id=='busy'


def test_idle_reopen_can_download_last_completed_manifest_without_marking_edit_fresh(tmp_path,monkeypatch):
 monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
 p=create_project('R2 reopen',str(tmp_path/'data/Projects/R2.zuckervid'))
 final=p.exports_dir/'completed.mp4';final.write_bytes(b'persisted completed R2 video')
 manifest=p.artifacts_dir/'export_manifest.json';atomic_write_json(manifest,{'exports':[{'path':str(final),'platform':'youtube'}]})
 p.data['stages']['export'].update(status='stale',outputs={'export_manifest':str(manifest)});p.save()
 c=api.create_app(str(p.folder),dev=True).test_client()
 response=c.get('/api/v1/wizard/result');assert response.status_code==200
 assert response.data==final.read_bytes()
 assert json.loads(p.json_path.read_text())['stages']['export']['status']=='stale'


def test_missing_saved_export_is_not_fabricated_on_idle_reopen(tmp_path,monkeypatch):
 monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
 p=create_project('Missing',str(tmp_path/'data/Projects/Missing.zuckervid'))
 manifest=p.artifacts_dir/'export_manifest.json';atomic_write_json(manifest,{'exports':[{'path':str(p.exports_dir/'gone.mp4')}]})
 p.data['stages']['export'].update(status='stale',outputs={'export_manifest':str(manifest)});p.save()
 assert api.create_app(str(p.folder),dev=True).test_client().get('/api/v1/wizard/result').status_code==404


def test_running_render_does_not_fall_back_to_previous_export(tmp_path,monkeypatch):
 monkeypatch.setenv('ZUCKER_DATA_ROOT',str(tmp_path/'data'))
 p=create_project('Active',str(tmp_path/'data/Projects/Active.zuckervid'))
 final=p.exports_dir/'previous.mp4';final.write_bytes(b'previous')
 manifest=p.artifacts_dir/'export_manifest.json';atomic_write_json(manifest,{'exports':[{'path':str(final)}]})
 p.data['stages']['export'].update(status='stale',outputs={'export_manifest':str(manifest)});p.save()
 runner=WizardRunner();runner._job=WizardJob(id='active',status='running',project_path=str(p.folder));monkeypatch.setattr(api,'WizardRunner',lambda:runner)
 assert api.create_app(str(p.folder),dev=True).test_client().get('/api/v1/wizard/result').status_code==404

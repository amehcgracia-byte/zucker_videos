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

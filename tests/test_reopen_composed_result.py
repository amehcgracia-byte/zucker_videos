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

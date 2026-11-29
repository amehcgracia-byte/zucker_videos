import json
from copy import deepcopy
from types import SimpleNamespace
import pytest
from server import editor_state as store

def draft(step='captions'):
 return {'step':step,'audioTask':None,'captions':{'list':[{'text':'Una canción','start':2.3,'end':5.9,'x':30,'y':75,'size':61,'color':'#FF4F2E','font':'Georgia','effect':'fade','words':[{'text':'Una','start':2.3,'end':2.8}]}],'style':'clean_bottom','timed':True,'title':'Encore'}}

def test_close_reopen_preserves_draft_and_all_other_edits(tmp_path):
 p=SimpleNamespace(folder=tmp_path)
 cuts={'segments':[{'camera':'cam-2','duration':3.4,'zoom':2,'x':.2,'y':.7,'speed':.5,'motion':{'type':'pan'}}]}
 (tmp_path/'edit_plan.json').write_text(json.dumps(cuts));(tmp_path/'cue_track.json').write_text('{"cues":["applied"]}')
 originals={f.name:f.read_bytes() for f in tmp_path.iterdir()}
 for step in ('frames','captions','mix','result'):
  old=store.read(p);saved=store.save(p,{'project_id':str(tmp_path),'revision':old['revision'],'state':draft(step)})
  reopened=store.read(SimpleNamespace(folder=tmp_path))
  assert reopened==saved and reopened['state']==draft(step)
 assert all((tmp_path/k).read_bytes()==v for k,v in originals.items())

def test_conflict_wrong_project_and_invalid_data_preserve_previous(tmp_path):
 p=SimpleNamespace(folder=tmp_path);old=store.read(p);body={'project_id':str(tmp_path),'revision':old['revision'],'state':draft()};saved=store.save(p,body)
 with pytest.raises(store.RecoveryConflict):store.save(p,body)
 for key,value in [('project_id','/another-owner'),('state',{'step':'../../private'})]:
  bad={**body,'revision':saved['revision'],key:value}
  with pytest.raises(ValueError):store.save(p,bad)
 bad=deepcopy(body);bad['state']['captions']['list'][0]['start']=float('nan')
 with pytest.raises(ValueError):store.save(p,bad)
 assert store.read(p)==saved

def test_symlink_and_two_projects(tmp_path):
 a=tmp_path/'a';b=tmp_path/'b';a.mkdir();b.mkdir();pa=SimpleNamespace(folder=a);pb=SimpleNamespace(folder=b)
 store.save(pa,{'project_id':str(a),'revision':store.read(pa)['revision'],'state':draft()})
 assert store.read(pb)['state']=={}
 (b/'editor_state.json').symlink_to(a/'editor_state.json')
 with pytest.raises(ValueError):store.read(pb)

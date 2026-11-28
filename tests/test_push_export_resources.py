import pytest
from core.project import create_project
from core.stages import export

@pytest.mark.parametrize('workers',[1,2,4])
def test_explicit_worker_budget_is_honored(tmp_path,workers):
 p=create_project('budget',str(tmp_path/'budget.zuckervid'))
 p.data['settings']['export']['segment_workers']=workers
 assert export._segment_worker_count(p,20)==workers

@pytest.mark.parametrize('text,expected',[
 ('Failed to configure output pad on Parsed_scale_10: Resource temporarily unavailable',True),
 ('pthread_create failed',True),('Cannot allocate memory',True),
 ('Invalid argument',False),('No such file or directory',False)])
def test_resource_retry_is_limited_to_resource_failure(text,expected):
 assert export._resource_exhaustion(export.SegmentRenderError(2,'camera.mp4',export.FFmpegError(text)))==expected

def test_original_proxy_conflict_rejected_before_ffmpeg(tmp_path):
 p=create_project('pairs',str(tmp_path/'pairs.zuckervid'))
 p.data['inputs']['videos']=[{'path':'/source/a.mov','normalized':{'path':'/proxy/a.mp4'}},{'path':'/source/b.mov','normalized':{'path':'/proxy/b.mp4'}}]
 with pytest.raises(ValueError,match='different registered videos'):
  export._segment_source_info(p,{'source_path':'/source/b.mov','clip_path':'/proxy/a.mp4'})
 assert export._segment_source_info(p,{'source_path':'/source/a.mov','clip_path':'/proxy/a.mp4'})['source_path']=='/source/a.mov'

def test_exhaustion_joins_workers_before_single_retry(tmp_path,monkeypatch):
 import threading,time
 p=create_project('retry',str(tmp_path/'retry.zuckervid'))
 p.data['settings']['export']['segment_workers']=2
 master=tmp_path/'master.wav';master.write_bytes(b'test')
 camera=tmp_path/'camera.mp4';camera.write_bytes(b'test')
 segments=[{'source_path':str(camera),'clip_path':str(camera),'clip_start_sec':i*2,'master_start_sec':i*2,'duration_sec':2} for i in range(3)]
 monkeypatch.setattr(export,'_branding_none',lambda:True)
 monkeypatch.setattr(export,'_check_export_disk_space',lambda *_:None)
 monkeypatch.setattr(export,'_verification_overlap_enabled',lambda _:False)
 monkeypatch.setattr(export,'_spherical_sources_to_prepare',lambda *_:{})
 monkeypatch.setattr(export,'_watermark_path',lambda:None)
 active=0;lock=threading.Lock();attempts=[]
 def work(*args,**kwargs):
  nonlocal active
  with lock:active+=1
  try:
   time.sleep(.03)
   raise export.FFmpegError('Failed to configure output pad: Resource temporarily unavailable')
  finally:
   with lock:active-=1
 monkeypatch.setattr(export,'_render_segment_job',work)
 actual=export._render_plan
 def observe(*args,**kwargs):
  attempts.append(kwargs.get('_serial_resource_retry',False))
  if kwargs.get('_serial_resource_retry'):
   assert active==0
   assert args[1] is segments
   assert args[5]==4000000
   return
  return actual(*args,**kwargs)
 monkeypatch.setattr(export,'_render_plan',observe)
 export._render_plan(p,segments,str(master),tmp_path/'out.mp4','reel',4000000,[],lambda *_:None)
 assert attempts==[False,True]

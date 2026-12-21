"""Tiny real frame checks; no full project render, model or user media."""
import json,subprocess
import numpy as np
import pytest
from core.flat_framing import filtergraph
from core.stages import export

def image(tmp_path):
 from PIL import Image
 pixels=np.zeros((180,320,3),dtype=np.uint8)
 pixels[:90,:160]=[255,0,0];pixels[:90,160:]=[0,255,0]
 pixels[90:,:160]=[0,0,255];pixels[90:,160:]=[255,255,255]
 path=tmp_path/'quadrants.png';Image.fromarray(pixels).save(path);return path

def frame(source,spec,aspect=9/16):
 graph=filtergraph(spec,aspect_ratio=aspect)+',scale=90:160'
 raw=subprocess.check_output(['ffmpeg','-v','error','-i',str(source),'-vf',graph,'-frames:v','1','-pix_fmt','rgb24','-f','rawvideo','-'])
 return np.frombuffer(raw,np.uint8).reshape(160,90,3)

def test_pan_at_zoom_one_reads_different_real_source_pixels(tmp_path):
 source=image(tmp_path)
 left=frame(source,{'zoom':1,'x':.2,'y':.5});right=frame(source,{'zoom':1,'x':.8,'y':.5})
 assert left[30,45,0]>245 and left[30,45,1]<10
 assert right[30,45,1]>245 and right[30,45,0]<10
 assert left[130,45,2]>245 and right[130,45].min()>245

def test_vertical_pan_does_not_change_zoom_or_horizontal_focus(tmp_path):
 source=image(tmp_path);a=frame(source,{'zoom':2,'x':.25,'y':.25});b=frame(source,{'zoom':2,'x':.25,'y':.75})
 assert a[80,45,0]>245 and a[80,45,2]<10
 assert b[80,45,2]>245 and b[80,45,0]<10

def test_export_and_review_use_exact_same_vertical_crop(tmp_path,monkeypatch):
 from core.review_previews import _reel_graph
 from types import SimpleNamespace
 source=image(tmp_path);segment={'flat_framing':{'zoom':1,'x':.2,'y':.5},'duration_sec':.1,'motion_enabled':False}
 monkeypatch.setattr(export,'_reel_letterbox_filter',lambda *a:None)
 graph=export._segment_filtergraph('reel',.1,{}, {},has_watermark=False,text_enabled=False,segment=segment)
 preview=_reel_graph(SimpleNamespace(),segment,{})
 crop=filtergraph(segment['flat_framing'],aspect_ratio=9/16)
 assert crop in graph and crop in preview
 # Decode one actual frame from both pipeline graphs at a small final size.
 frames=[]
 for g in (graph,preview):
  g=g[:-3]+'[original];[original]scale=90:160[v]'
  raw=subprocess.check_output(['ffmpeg','-v','error','-i',str(source),'-filter_complex',g,'-map','[v]','-frames:v','1','-pix_fmt','rgb24','-f','rawvideo','-'])
  frames.append(np.frombuffer(raw,np.uint8).reshape(160,90,3))
 assert np.abs(frames[0].astype(float)-frames[1]).mean()<3

def test_portrait_sphere_matches_browser_ray_geometry(tmp_path):
 from PIL import Image
 from core.spherical_view import spherical_view_filter
 w,h=720,360
 y,x=np.mgrid[0:h,0:w];pixels=np.stack([x/w*255,y/h*255,np.zeros_like(x)],axis=-1).astype(np.uint8)
 source=tmp_path/'equirectangular.png';Image.fromarray(pixels).save(source)
 graph=spherical_view_filter('equirect',0,0,95,aspect_ratio=9/16,width=90,height=160)
 raw=subprocess.check_output(['ffmpeg','-v','error','-i',str(source),'-vf',graph,'-frames:v','1','-pix_fmt','rgb24','-f','rawvideo','-'])
 rendered=np.frombuffer(raw,np.uint8).reshape(160,90,3)
 # Same perspective ray as WebSphere's aspect uniform, tested on recognizable
 # longitude/latitude gradients against the actual canonical v360 projection.
 for row,col in ((80,45),(20,20),(140,70),(30,65)):
  qx=(col+.5)/90*2-1;qy=1-(row+.5)/160*2
  tangent=np.tan(np.radians(95)/2);ray=np.array([qx*tangent,qy*tangent/(9/16),1.]);ray/=np.linalg.norm(ray)
  expected=np.array([(.5+np.arctan2(ray[0],ray[2])/(2*np.pi))*255,(.5-np.arcsin(ray[1])/np.pi)*255])
  assert np.abs(rendered[row,col,:2]-expected).max()<3

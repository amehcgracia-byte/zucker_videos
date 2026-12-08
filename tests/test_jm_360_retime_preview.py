"""Actual FFmpeg time samples for sphere/reel retiming, not only command mocks."""
import hashlib
import itertools
import random
import subprocess
import wave
import pytest
from core.project import create_project,file_record
from core.media_validation import validate_camera_video_metadata
from core.ffmpeg import ffprobe
from core import review_previews
from core.stages import export

# Widely separated chroma/luma symbols, robust to SDR conversion. The
# deterministic nonrepeating sequence identifies the entire source window
# independently of projection/crop. Adjacent and two-away symbols differ.
PALETTE=list(itertools.product((72,175),(75,180),(75,180)))
rng=random.Random(602)
SYMBOLS=[]
for _ in range(72):
    SYMBOLS.append(rng.choice([i for i in range(len(PALETTE)) if i not in SYMBOLS[-2:]]))
assert len({tuple(SYMBOLS[i:i+8]) for i in range(len(SYMBOLS)-7)})==len(SYMBOLS)-7
@pytest.fixture(scope="module")
def labelled_media(tmp_path_factory):
    tmp=tmp_path_factory.mktemp("jm-labels")
    # Whole-frame chroma symbols survive reprojection and crop. They
    # identify the sequence, not the spatial accuracy of the projection.
    out={}
    for name,w,h in (("sphere",640,320),("flat",640,360)):
        path=tmp/(name+".mp4")
        raw=b"".join(bytes([y])*(w*h)+bytes([u])*(w*h//4)+bytes([v])*(w*h//4) for y,u,v in (PALETTE[i] for i in SYMBOLS))
        subprocess.run(["ffmpeg","-v","error","-f","rawvideo","-pix_fmt","yuv420p","-s",f"{w}x{h}","-r","30","-i","pipe:0","-c:v","libx264","-qp","0","-threads","1","-color_range","tv","-colorspace","bt709","-color_primaries","bt709","-color_trc","bt709",str(path)],input=raw,check=True,timeout=60)
        out[name]=path
    return out

def decoded_values(path):
    data=subprocess.check_output(["ffmpeg","-v","error","-i",str(path),"-map","0:v:0","-an","-vf","crop=32:32:(iw-32)/2:(ih-32)/2,scale=2:2:flags=area,format=yuv444p","-fps_mode","passthrough","-f","rawvideo","pipe:1"],timeout=60)
    assert len(data)%12==0
    return [tuple(round(sum(data[i+c:i+c+4])/4) for c in (0,4,8)) for i in range(0,len(data),12)]

def identities(values, palette):
    return [min(range(len(palette)),key=lambda i:sum((a-b)**2 for a,b in zip(value,palette[i]))) for value in values]

@pytest.mark.parametrize("layout,speed",[
    ("stage-sphere-static",0.5),("stage-sphere-moving",2.0),
    ("reel-flat",0.5),("reel-flat",2.0),
    ("reel-sphere-static",2.0),("reel-sphere-moving",0.5),
])
@pytest.mark.parametrize("start_frame",[0,9])
def test_retime_sampled_review_matches_export(labelled_media,tmp_path,monkeypatch,layout,speed,start_frame):
    is_sphere="sphere" in layout
    moving="moving" in layout
    reel=layout.startswith("reel")
    platform="reel" if reel else "youtube"
    src=labelled_media["sphere" if is_sphere else "flat"]
    source_hash=hashlib.sha256(src.read_bytes()).hexdigest()
    monkeypatch.setenv("ZUCKER_DATA_ROOT",str(tmp_path/"storage"))
    monkeypatch.setenv("ZUCKER_GLOBAL_CACHE",str(tmp_path/"cache"))
    monkeypatch.setattr(export,"_watermark_path",lambda:None)
    monkeypatch.setattr(export,"_ffmpeg_supports_filter",lambda _:False)
    project=create_project("Retime synthetic",str(tmp_path/"Test.zuckervid"))
    project.data["settings"]["wizard"]={"platform":platform}
    project.data["settings"]["edit"]["video_light"]={"enabled":False}
    record=file_record(str(src));record["probe"]=validate_camera_video_metadata(ffprobe(str(src))).summary
    if is_sphere:record["probe"]["projection"]="equirect"
    project.data["inputs"]["videos"]=[record]
    master=tmp_path/"master.wav"
    with wave.open(str(master),"wb") as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(8000);f.writeframes(b"\x01\x00"*24000)
    project.data["inputs"]["master"]={"path":str(master)}
    shot={"source_path":str(src),"clip_path":str(src),"clip_start_sec":start_frame/30,"master_start_sec":0.0,"duration_sec":1.0,"playback_speed":speed,"review_full_shot":True}
    if is_sphere:
        shot.update(projection="equirect",motion_enabled=moving,spherical_shot={"type":"singer","yaw":25,"pitch":-4,"fov":80,"projection_preset":"linear","runtime_motion_enabled":moving})
        if moving:shot["spherical_shot"]["movement"]="pan_left"
    if reel:shot.update(review_canvas="reel",review_layout="9:16")
    shot=export._frame_normalized_segments([shot])[0]
    assert review_previews.preview_path(project,0,shot)!=review_previews.preview_path(project,0,{**shot,"playback_speed":1.0})
    preview=review_previews.render_preview(project,0,shot)
    out=tmp_path/"export.mp4"
    mode=export._render_segment(project,shot,"",out,platform,2_000_000,{}, {},force_cpu=True)
    # Static spheres can use an explicitly generated equirectangular
    # intermediate. Never claim this as direct-original-only export.
    assert mode in ("original","spherical_export_proxy")
    if not is_sphere or moving:assert mode=="original"
    source_values=decoded_values(src)
    palette=[source_values[SYMBOLS.index(i)] for i in range(len(PALETTE))]
    assert identities(source_values,palette)==SYMBOLS
    p,e=identities(decoded_values(preview),palette),identities(decoded_values(out),palette)
    assert len(p)==len(e)==30,(len(p),len(e))
    print(layout,speed,start_frame,mode,"preview",p,"export",e,flush=True)
    assert p==e,(p,e)
    assert e==[SYMBOLS[start_frame+(int(i/2) if speed==0.5 else i*2)] for i in range(30)],e
    streams=ffprobe(str(preview))["streams"]
    a=next(s for s in streams if s["codec_type"]=="audio")
    assert abs(float(a["duration"])-1.0)<=1/30
    assert hashlib.sha256(src.read_bytes()).hexdigest()==source_hash


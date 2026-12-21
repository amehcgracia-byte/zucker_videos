"""Original-source CFR30 frame identity, including persisted 6-decimal cuts."""
import shutil
import subprocess
from pathlib import Path

import pytest
from core.ffmpeg import ffprobe
from core.media_validation import validate_camera_video_metadata
from core.project import create_project, file_record
from core.stages.export import _frame_normalized_segments, _render_segment

FFMPEG=shutil.which("ffmpeg")

@pytest.fixture
def frame_source(tmp_path,monkeypatch):
    if not FFMPEG:pytest.skip("FFmpeg unavailable")
    storage=tmp_path/"storage";storage.mkdir()
    monkeypatch.setenv("ZUCKER_DATA_ROOT",str(storage))
    monkeypatch.setattr("core.stages.export._watermark_path",lambda:None)
    monkeypatch.setattr("core.stages.export._ffmpeg_supports_filter",lambda name:False)
    source=tmp_path/"source.mp4"
    w,h=640,360
    raw=[]
    for i in range(96):
        line=b"".join(bytes([210 if i&(1<<bit) else 40])*(w//8) for bit in range(8))
        raw.append(line*h+bytes([128])*(w*h//2))
    subprocess.run([FFMPEG,"-v","error","-nostdin","-n","-f","rawvideo","-pix_fmt","yuv420p","-s",f"{w}x{h}","-r","30","-i","pipe:0","-c:v","libx264","-qp","0","-threads","1","-pix_fmt","yuv420p",str(source)],input=b"".join(raw),check=True,timeout=60)
    project=create_project("Synthetic exact frames",str(tmp_path/"Test.zuckervid"))
    record=file_record(str(source));record["probe"]=validate_camera_video_metadata(ffprobe(str(source))).summary
    assert record["probe"]["cfr"] is True and record["probe"]["fps"]==30
    project.data["inputs"]["videos"]=[record]
    return source,project

def decoded_indices(path):
    raw=subprocess.check_output([FFMPEG,"-v","error","-i",str(path),"-map","0:v:0","-an","-vf","scale=8:1:flags=area,format=gray","-fps_mode","passthrough","-f","rawvideo","pipe:1"],timeout=60)
    assert len(raw)%8==0
    return [sum((1<<bit) for bit,b in enumerate(raw[i:i+8]) if b>128) for i in range(0,len(raw),8)]

@pytest.mark.parametrize("start,count",[(0,1),(60,7),(61,7),(62,7),(62,1),(63,7),(95,1)])
def test_actual_render_keeps_exact_source_frame(frame_source,tmp_path,start,count):
    source,project=frame_source
    assert decoded_indices(source)==list(range(96))
    segment=_frame_normalized_segments([{"clip_path":str(source),"source_path":str(source),"clip_start_sec":start/30,"master_start_sec":0,"duration_sec":count/30}])[0]
    output=tmp_path/"segment.mp4";commands=[]
    result=_render_segment(project,segment,"",output,"youtube",4_000_000,{}, {},command_recorder=commands,force_cpu=True)
    assert result=="original"
    assert decoded_indices(output)==list(range(start,start+count))
    assert commands and commands[-1][commands[-1].index("-i")+1]==str(source)

def test_flat_grid_does_not_change_unverified_or_retimed_paths():
    from core.stages.export import _segment_video_command_base
    segment={"clip_start_sec":2.066667,"duration_sec":.233333,"frame_count":7}
    for shot,probe in [
        ({**segment,"playback_speed":1.5},{"fps":30,"cfr":True}),
        ({**segment,"spherical_shot":{"type":"static"}},{"fps":30,"cfr":True}),
        (segment,{"fps":24,"cfr":True}),
        (segment,{"fps":30,"cfr":False}),
        ({**segment,"clip_start_sec":2.067},{"fps":30,"cfr":True}),
        (segment,{"fps":30,"cfr":True,"projection":"equirect"}),
        (segment,{"fps":30}),
    ]:
        args=_segment_video_command_base("ffmpeg","/missing/source.mp4",shot,shot["duration_sec"],source_probe=probe)
        assert args[args.index("-ss")+1]==f'{shot["clip_start_sec"]:.3f}'

@pytest.mark.parametrize("platform",["youtube","reel"])
def test_complete_original_export_preserves_interior_cut_identity(tmp_path,monkeypatch,platform):
    import json,math,wave,hashlib
    from array import array
    from core.stages.export import ExportStage
    from core.stages.base import write_artifact_json
    if not FFMPEG:pytest.skip("FFmpeg unavailable")
    storage=tmp_path/"storage";storage.mkdir()
    monkeypatch.setenv("ZUCKER_DATA_ROOT",str(storage))
    (storage/"config.json").write_text(json.dumps({"branding":{"mode":"none"}}))
    source=tmp_path/"original.mp4";master=tmp_path/"master.wav"
    w,h=640,360
    frames=[]
    for i in range(96):
        luminance=b"".join(bytes([210 if i&(1<<bit) else 40])*(w*(h//8)) for bit in range(8))
        frames.append(luminance+bytes([128])*(w*h//2))
    # Real H.264 GOP/B-frame source, not the lossless diagnostic source.
    subprocess.run([FFMPEG,"-v","error","-nostdin","-n","-f","rawvideo","-pix_fmt","yuv420p","-s",f"{w}x{h}","-r","30","-i","pipe:0","-c:v","libx264","-crf","18","-g","60","-bf","3","-threads","1","-pix_fmt","yuv420p",str(source)],input=b"".join(frames),check=True,timeout=60)
    original_hash=hashlib.sha256(source.read_bytes()).hexdigest()
    with wave.open(str(master),"wb") as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(48000)
        f.writeframes(array("h",(int(10000*math.sin(2*math.pi*437*i/48000)) for i in range(48000*6))).tobytes())
    windows=[(0,60),(62,7),(95,1),(62,1),(30,60)]
    cursor=0;shots=[]
    for start,count in windows:
        shots.append({"clip_path":str(source),"source_path":str(source),"clip_start_sec":start/30,"master_start_sec":cursor/30,"duration_sec":count/30})
        cursor+=count
    project=create_project("Original synthetic "+platform,str(tmp_path/"Test.zuckervid"))
    record=file_record(str(source));record["probe"]=validate_camera_video_metadata(ffprobe(str(source))).summary
    assert record["probe"]["valid_video"] and record["probe"]["cfr"]
    project.data["inputs"]["videos"]=[record];project.data["inputs"]["master"]=file_record(str(master))
    project.data["settings"]["export"]["segment_workers"]=1
    project.data["settings"]["wizard"]={"platform":platform}
    project.save()
    plan=project.artifacts_dir/"edit_plan.json"
    write_artifact_json(plan,{"platform":platform,"segments":shots})
    before=plan.read_bytes()
    ExportStage().run(project,lambda *_:None)
    manifest=json.loads((project.artifacts_dir/"export_manifest.json").read_text())
    output=Path(manifest["exports"][0]["path"])
    streams=ffprobe(str(output))["streams"]
    video=next(s for s in streams if s["codec_type"]=="video")
    audio=next(s for s in streams if s["codec_type"]=="audio")
    assert int(video["nb_frames"])==cursor
    assert abs(float(video["duration"])-float(audio["duration"]))<=1/30
    if platform=="reel":assert (video["width"],video["height"])==(1080,1920)
    else:assert (video["width"],video["height"])==(1920,1080)
    # The existing intro/outro fades intentionally change visible pixels;
    # use the interior windows for the decoded-source identity assertion.
    raw=subprocess.check_output([FFMPEG,"-v","error","-i",str(output),"-map","0:v:0","-an","-vf","scale=1:8:flags=area,format=gray","-fps_mode","passthrough","-f","rawvideo","pipe:1"],timeout=60)
    indices=[sum(1<<bit for bit,b in enumerate(raw[i:i+8]) if b>128) for i in range(0,len(raw),8)]
    assert len(indices)==cursor
    assert indices[60:69]==list(range(62,69))+[95,62]
    assert plan.read_bytes()==before and hashlib.sha256(source.read_bytes()).hexdigest()==original_hash
    print(f"{platform}: frames={cursor}, audio={audio['duration']}, cuts={indices[60:69]}, original_sha={original_hash}")

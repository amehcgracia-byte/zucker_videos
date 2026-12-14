import hashlib, json, subprocess, wave
import pytest
from test_jm_exact_frame_seek import frame_source, decoded_indices, FFMPEG
from core import review_previews
from core.ffmpeg import ffprobe
from core.media_validation import validate_camera_video_metadata
from core.project import file_record
from core.stages import export

@pytest.mark.parametrize("speed", [0.5, 1.0, 2.0])
@pytest.mark.parametrize("start", [0.6, 1.1])
def test_vfr_nonzero_pts_preview_export(frame_source, tmp_path, start, speed):
    source, project=frame_source
    original=tmp_path/"vfr-offset.mp4"
    subprocess.run([FFMPEG,"-v","error","-nostdin","-i",str(source),"-vf","select='not(mod(n,5))+eq(mod(n,5),2)+eq(mod(n,5),3)'","-fps_mode","vfr","-c:v","libx264","-qp","0","-threads","1","-output_ts_offset","1.25",str(original)],check=True,timeout=60)
    timestamps=json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","v:0","-show_entries","frame=best_effort_timestamp_time","-of","json",str(original)]))["frames"]
    pts=[float(row["best_effort_timestamp_time"]) for row in timestamps]
    intervals=sorted({round(b-a,3) for a,b in zip(pts,pts[1:])})
    assert pts[0]>1 and len(intervals)>1,(pts[0],intervals)
    record=file_record(str(original));record["probe"]=validate_camera_video_metadata(ffprobe(str(original))).summary
    assert record["probe"]["cfr"] is False,record["probe"]
    project.data["inputs"]["videos"]=[record]
    project.data["settings"]["wizard"]={"platform":"youtube"}
    master=tmp_path/"master.wav"
    with wave.open(str(master),"wb") as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(8000);f.writeframes(b"\x01\x00"*32000)
    project.data["inputs"]["master"]={"path":str(master)}
    original_sha=hashlib.sha256(original.read_bytes()).hexdigest()
    shot=export._frame_normalized_segments([{"source_path":str(original),"clip_path":str(original),"clip_start_sec":start,"master_start_sec":.25,"duration_sec":1.0,"playback_speed":speed}])[0]
    shot["review_full_shot"]=True
    preview=review_previews.render_preview(project,0,shot)
    target=tmp_path/"export.mp4"
    assert export._render_segment(project,shot,"",target,"youtube",2_000_000,{}, {},force_cpu=True)=="original"
    p,e=decoded_indices(preview),decoded_indices(target)
    print("VFR",start,"speed",speed,"PTS0",pts[0],"intervals",intervals,"preview",p,"export",e)
    assert len(e)==30 and len(p)==15
    assert p==e[::2],(p,e[::2])
    assert hashlib.sha256(original.read_bytes()).hexdigest()==original_sha
    streams=ffprobe(str(preview))["streams"]
    assert abs(float(next(x for x in streams if x["codec_type"]=="audio")["duration"])-1.0)<=1/30

from pathlib import Path
import os
import pytest
from PIL import Image
from server.inbox import classify_file, classify_paths

@pytest.mark.parametrize("suffix,fmt",[(".jpg","JPEG"),(".png","PNG"),(".webp","WEBP")])
def test_verified_photo_opt_in(tmp_path,suffix,fmt):
    image=tmp_path/("still"+suffix)
    Image.new("RGB",(64,48),"red").save(image,format=fmt)
    assert classify_file(image)["kind"]!="photos"
    result=classify_paths([str(image)],allow_still=True)
    assert len(result["photos"])==1
    assert result["photos"][0]["media_kind"]=="photo"
    assert result["photos"][0]["probe"]=={"width":64,"height":48}

def test_fake_photo_rejected(tmp_path):
    path=tmp_path/"bad.jpg";path.write_bytes(b"not an image")
    assert classify_file(path,allow_still=True)["kind"]=="ignored"

def test_real_jpgs():
    root=os.environ.get("MONTARA_A122_REAL_INPUTS")
    if not root:pytest.skip("real-media directory not supplied")
    paths=sorted(Path(root).glob("photo-*.jpg"))
    assert len(paths)>=3
    result=classify_paths([str(p) for p in paths],allow_still=True)
    assert len(result["photos"])==len(paths)

def test_real_photo_renders_in_existing_segment_command(tmp_path):
    import subprocess,json
    from core.stages.export import _segment_video_command_base
    root=os.environ.get("MONTARA_A122_REAL_INPUTS")
    if not root:pytest.skip("real-media directory not supplied")
    source=next(iter(sorted(Path(root).glob("photo-*.jpg"))))
    dest=tmp_path/"clip.mp4"
    cmd=_segment_video_command_base("ffmpeg",str(source),{"media_kind":"photo","clip_start_sec":0},1.5)
    subprocess.run(cmd+["-vf","scale=320:180,format=yuv420p","-an","-c:v","libx264","-frames:v","45",str(dest)],check=True,capture_output=True)
    info=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",str(dest)]))
    video=info["streams"][0]
    assert int(video["nb_frames"])==45
    assert abs(float(video["duration"])-1.5)<.04

def test_real_photo_uses_normal_project_ingest_and_cut(tmp_path,monkeypatch):
    from core.project import create_project
    from core.stages.ingest import IngestStage
    from core.stages.cut import CutStage,load_coverage
    from core.stages.edit import _reel_promo_plan_pass
    from server.inbox import register_selected_inputs
    root=os.environ.get("MONTARA_A122_REAL_INPUTS")
    if not root:pytest.skip("real-media directory not supplied")
    root=Path(root)
    images=sorted(root.glob("photo-*.jpg"))
    assert len(images)>=3
    data=tmp_path/"data";data.mkdir()
    monkeypatch.setenv("ZUCKER_DATA_ROOT",str(data))
    monkeypatch.setenv("HOME",str(tmp_path/"home"))
    project=create_project("A122 real QA",str(tmp_path/"project"))
    project.data["settings"]["wizard"]={"platform":"reel","reel_duration_sec":30}
    register_selected_inputs(project,master_path=str(root/"long-music.m4a"),
                             video_paths=[str(p) for p in images],append_videos=False,allow_still=True)
    assert len(project.data["inputs"]["videos"])==len(images)
    assert all(r.get("media_kind")=="photo" for r in project.data["inputs"]["videos"])
    IngestStage().run(project,lambda *args:None)
    CutStage().run(project,lambda *args:None)
    coverage=load_coverage(project)
    result=_reel_promo_plan_pass(coverage,{},project.data["settings"],None,check_damage=False)
    assert {s["source_path"] for s in result["segments"]}=={str(p.resolve()) for p in images}
    assert abs(sum(s["duration_sec"] for s in result["segments"])-30)<.001

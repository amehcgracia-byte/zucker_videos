from core.shot_review import _review_candidate_pool, _replacement_candidates, _candidate_keys
from core.stages.edit import bind_segment_source
from server.edit_timeline import snapshot,roll
from core.project import create_project
from core.storage import whisper_model_path
import pytest

def test_photo_boundaries_do_not_probe_duration(tmp_path,monkeypatch):
    import server.edit_timeline as timeline
    def unsupported(*args):raise AssertionError('still image has no video duration')
    monkeypatch.setattr(timeline,'duration',unsupported)
    p=create_project('photos',str(tmp_path/'photos.zuckervid'))
    data={'platform':'reel','segments':[dict(media_kind='photo',source_path='a.jpg',clip_start_sec=0,master_start_sec=0,duration_sec=2),
                                      dict(media_kind='photo',source_path='b.jpg',clip_start_sec=0,master_start_sec=2,duration_sec=3)]}
    result=snapshot(p,'music',data)
    assert result['boundaries'][0]['min']==.2
    assert result['boundaries'][0]['max']==4.8
    roll(data,'music',1,2.5)
    assert data['segments'][1]['clip_start_sec']==0
    assert sum(s['duration_sec'] for s in data['segments'])==5

def test_alternatives_have_one_frame_per_photo():
    a=dict(media_kind='photo',path='/tmp/a.jpg',duration_sec=0,offset_sec=0)
    b=dict(media_kind='photo',path='/tmp/b.jpg',duration_sec=0,offset_sec=0)
    current=dict(media_kind='photo',clip_path=a['path'],source_path=a['path'],clip_start_sec=0,duration_sec=3)
    pool,_=_review_candidate_pool({'sources':[a,b]},[current],current,'reel')
    assert len(pool)==2
    alternatives,_=_replacement_candidates(pool,current,_candidate_keys(current,False),'reel')
    assert [c[1]['path'] for c in alternatives]==[b['path']]
    assert 'media_kind' not in bind_segment_source(current,{'path':'/tmp/movie.mp4'})
    assert bind_segment_source({},b)['media_kind']=='photo'

def test_installed_small_model_is_required_when_configured(tmp_path,monkeypatch):
    monkeypatch.setenv('MONTARA_WHISPER_SMALL_DIR',str(tmp_path))
    with pytest.raises(FileNotFoundError):whisper_model_path('small')
    for f in ('model.bin','config.json','tokenizer.json','vocabulary.txt'):(tmp_path/f).touch()
    assert whisper_model_path('small')==str(tmp_path)

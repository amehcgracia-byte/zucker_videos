import json
from pathlib import Path

from server.document_cache import read,revision,file_revision


def test_read_snapshot_is_reused_and_atomic_replacement_invalidates_it(tmp_path):
    p=tmp_path/'edit.json';p.write_text('{"segments":[{"value":1}]}')
    first=read(p);digest=revision(first)
    assert read(p) is first
    replacement=tmp_path/'new.json';replacement.write_text('{"segments":[{"value":2}]}');replacement.replace(p)
    assert read(p)['segments'][0]['value']==2
    assert file_revision(p)!=digest


def test_writable_snapshot_cannot_contaminate_readers(tmp_path):
    p=tmp_path/'edit.json';p.write_text('{"segments":[{"crop":{"x":0.5}}]}')
    writer=read(p,mutable=True);writer['segments'][0]['crop']['x']=.9
    assert read(p)['segments'][0]['crop']['x']==.5
    assert revision(writer) is None


def test_single_shot_copy_on_write_keeps_other_shots_and_snapshot_unchanged(tmp_path):
    p=tmp_path/'edit.json';p.write_text('{"segments":[{"value":1},{"value":2}]}')
    original=read(p);writer=read(p,shallow_segments=True)
    writer['segments'][0]={**writer['segments'][0],'value':3}
    assert original['segments']==[{'value':1},{'value':2}]
    assert writer['segments'][1] is original['segments'][1]


def test_compact_save_publishes_warm_snapshot_and_keeps_all_values(tmp_path,monkeypatch):
    from server.document_cache import write
    p=tmp_path/'edit.json';data={'segments':[{'crop':{'x':.5},'analysis':[.1,.2]*100}]}
    write(p,data)
    assert json.loads(p.read_text())==data
    assert len(p.read_bytes())<len(json.dumps(data,indent=2).encode())
    monkeypatch.setattr('server.document_cache.json.loads',lambda _: (_ for _ in ()).throw(AssertionError('Must not reparse a committed snapshot')))
    assert read(p) is data
    assert file_revision(p)==revision(data)

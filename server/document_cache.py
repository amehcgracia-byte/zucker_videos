"""Bounded read snapshots of atomic editor documents; never cache mutable edits."""
import copy
import hashlib
import json
from collections import OrderedDict
from pathlib import Path
import threading

_LOCK=threading.RLock()
_CACHE=OrderedDict()
_LIMIT=2


def _signature(path):
    s=path.stat()
    return (str(path),s.st_dev,s.st_ino,s.st_mtime_ns,s.st_size)


def read(path, *, mutable=False, shallow_segments=False):
    path=Path(path)
    with _LOCK:
        key=_signature(path)
        hit=_CACHE.get(key)
        if hit is None:
            data=json.loads(path.read_text())
            # Refuse to associate bytes from one atomic replacement with another.
            if _signature(path)!=key:
                return read(path,mutable=mutable,shallow_segments=shallow_segments)
            digest=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()[:20]
            for prior in list(_CACHE):
                if prior[0]==key[0]:del _CACHE[prior]
            hit=(data,digest);_CACHE[key]=hit
            while len(_CACHE)>_LIMIT:_CACHE.popitem(last=False)
        _CACHE.move_to_end(key)
        if shallow_segments:
            return {**hit[0],'segments':list(hit[0].get('segments') or [])}
        return copy.deepcopy(hit[0]) if mutable else hit[0]


def revision(data):
    with _LOCK:
        return next((digest for original,digest in _CACHE.values() if original is data),None)


def file_revision(path):
    return revision(read(path))


def write(path,data):
    """Persist the same JSON values compactly, then publish the committed snapshot."""
    import os,tempfile
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    encoded=json.dumps(data,sort_keys=True,separators=(',',':')).encode()
    digest=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()[:20]
    fd,name=tempfile.mkstemp(prefix='.'+path.name+'.',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as file:
            file.write(encoded);file.write(b'\n');file.flush();os.fsync(file.fileno())
        with _LOCK:
            os.replace(name,path)
            for prior in list(_CACHE):
                if prior[0]==str(path):del _CACHE[prior]
            _CACHE[_signature(path)]=(data,digest)
            while len(_CACHE)>_LIMIT:_CACHE.popitem(last=False)
    except BaseException:
        try:os.unlink(name)
        except FileNotFoundError:pass
        raise

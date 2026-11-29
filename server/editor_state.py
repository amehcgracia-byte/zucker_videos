"""Per-project editor recovery metadata; media and applied edits stay untouched."""
import fcntl
import hashlib
import json
import math
from contextlib import contextmanager
from core.project import atomic_write_json

PHASES={'footage','cameras','frames','captions','mix','result','showReview'}
STYLES={'clean_bottom','karaoke_word','bold_pop','hard_shadow','neon_glow','lyric_serif'}
class RecoveryConflict(ValueError): pass

def validate(value):
    if not isinstance(value,dict) or set(value)-{'step','captions','audioTask','audio'} or value.get('step') not in PHASES:
        raise ValueError('Invalid editor phase')
    if value.get('audioTask') not in (None,'song','mix','session','master'):raise ValueError('Invalid audio task')
    audio=value.get('audio')
    if audio is not None:
        if not isinstance(audio,dict) or set(audio)!={'controls'} or not isinstance(audio['controls'],dict) or len(audio['controls'])>64:raise ValueError('Invalid audio state')
        for name,controls in audio['controls'].items():
            if not isinstance(name,str) or len(name)>255 or not isinstance(controls,dict) or set(controls)-{'fader_db','mute','pan','eq','fx'}:raise ValueError('Invalid audio controls')
        def safe(v,depth=0):
            if depth>6:return False
            if v is None or type(v) is bool:return True
            if type(v) in (int,float):return math.isfinite(v) and abs(v)<100000
            if isinstance(v,str):return len(v)<100
            if isinstance(v,dict):return len(v)<64 and all(isinstance(k,str) and len(k)<100 and safe(x,depth+1) for k,x in v.items())
            return False
        if not safe(audio['controls']):raise ValueError('Invalid audio controls')
    c=value.get('captions')
    if c is not None:
        if not isinstance(c,dict) or set(c)!={'list','style','timed','title'} or c['style'] not in STYLES or type(c['timed']) is not bool or not isinstance(c['title'],str) or len(c['title'])>500:raise ValueError('Invalid caption draft')
        if not isinstance(c['list'],list) or len(c['list'])>2000:raise ValueError('Invalid caption draft')
        for cue in c['list']:
            if not isinstance(cue,dict) or set(cue)-{'text','start','end','x','y','size','color','font','effect','words'}:raise ValueError('Invalid caption')
            if not isinstance(cue.get('text'),str) or len(cue['text'])>8000:raise ValueError('Invalid caption text')
            for key,lo,hi in [('start',0,86400),('end',0,86400),('x',0,100),('y',0,100),('size',1,500)]:
                v=cue.get(key)
                if key=='size' and v is None:continue
                if type(v) not in (int,float) or not math.isfinite(v) or not lo<=v<=hi:raise ValueError('Invalid caption timing or position')
            if cue['end']<cue['start']:raise ValueError('Invalid caption timing')
            for key in ('color','font','effect'):
                if cue.get(key) is not None and (not isinstance(cue[key],str) or len(cue[key])>80):raise ValueError('Invalid caption style')
            words=cue.get('words',[])
            if not isinstance(words,list) or len(words)>500:raise ValueError('Invalid caption words')
            for word in words:
                if not isinstance(word,dict) or set(word)-{'text','word','start','end','start_sec','end_sec'}:raise ValueError('Invalid caption word')
                for k,v in word.items():
                    if k in ('text','word'):
                        if not isinstance(v,str) or len(v)>500:raise ValueError('Invalid word')
                    elif type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=86400:raise ValueError('Invalid word timestamp')
    # Also bounds encoded bytes, including nested text and words.
    if len(json.dumps(value,allow_nan=False).encode())>220000:raise ValueError('Editor state too large')
    return value

@contextmanager
def locked(project):
    lock=project.folder/'editor_state.lock'
    if lock.is_symlink():raise ValueError('Invalid recovery lock')
    with lock.open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        yield

def read(project):
    path=project.folder/'editor_state.json'
    if path.is_symlink():raise ValueError('Invalid recovery metadata')
    raw=path.read_bytes() if path.exists() else b'{}'
    if len(raw)>240000:raise ValueError('Invalid recovery metadata')
    value=json.loads(raw)
    if value:validate(value)
    return {'project_id':str(project.folder),'revision':hashlib.sha256(raw).hexdigest()[:20],'state':value}

def save(project,body):
    if not isinstance(body,dict) or set(body)!={'project_id','revision','state'} or body['project_id']!=str(project.folder):raise ValueError('Wrong current project')
    validate(body['state'])
    with locked(project):
        current=read(project)
        if body['revision']!=current['revision']:raise RecoveryConflict('This edit changed in another tab. Reload before saving.')
        atomic_write_json(project.folder/'editor_state.json',body['state'])
        return read(project)


def register(app,state,require_project,json_body,error_response):
    from flask import jsonify,request
    @app.route('/api/v1/wizard/editor-state',methods=['GET','POST'])
    def api_wizard_editor_state():
        project=require_project(state)
        try:
            return jsonify(read(project) if request.method=='GET' else save(project,json_body()))
        except RecoveryConflict as exc:
            return error_response('editor_state_conflict',str(exc),409)
        except (ValueError,OSError) as exc:
            return error_response('editor_state_invalid',str(exc),400)

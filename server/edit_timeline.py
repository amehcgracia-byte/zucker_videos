"""Frame-aligned roll edits: a boundary moves, the programme clock stays fixed."""
import copy, hashlib, json, math, threading
from functools import lru_cache, wraps
from pathlib import Path
from flask import jsonify, request
from core.project import atomic_write_json
from core.show_review_history import record

LOCK = threading.RLock()
_FRAME_LOCKS = [threading.Lock() for _ in range(16)]
MIN = .2

@lru_cache(maxsize=256)
def _duration(path, size, mtime):
    from core.ffmpeg import ffprobe
    return float(ffprobe(path)['format']['duration'])

def one_to_one(moment):
    pictures=moment.get('pictures') or []
    if len(pictures)!=1:return None
    pic=pictures[0]
    if 'end' not in pic:return None
    return pic if abs(float(pic['end'])-float(pic.get('start',0))+float(pic.get('pad_before',0))+float(pic.get('pad_after',0))-(float(moment['end'])-float(moment['start'])))<.08 else None

def resize_picture(pic,length,edge):
    total=duration({'clip_path':pic['path']})
    if edge=='end':a=float(pic.get('start',0))-float(pic.get('pad_before',0));b=a+length
    else:b=float(pic['end'])+float(pic.get('pad_after',0));a=b-length
    start=max(0.,min(total-1/30,a));end=max(start+1/30,min(total,b))
    before=min(max(0.,-a),max(0.,length-(end-start)))
    pic.update(start=round(start,6),end=round(end,6),pad_before=round(before,6),pad_after=round(max(0.,length-(end-start)-before),6),keep_speed=True)

def duration(segment):
    path=next((Path(segment[k]) for k in ('clip_path','source_path','proxy_path') if segment.get(k) and Path(segment[k]).is_file()),Path(segment.get('clip_path') or segment.get('source_path') or ''))
    stat=path.stat()
    return _duration(str(path),stat.st_size,stat.st_mtime_ns)

def document_path(p, kind):
    names={'show':'show_plan.json','podcast':'show_podcast.json','story':'story_plan.json','music':'edit_plan.json'}
    if kind not in names:raise ValueError('Choose an edit mode')
    if kind=='podcast':
        from core.show_podcast import setup_path
        return setup_path(p)
    return p.artifacts_dir/names[kind]

def revision(data):
    from server.document_cache import revision as cached_revision
    return cached_revision(data) or hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()[:20]

def snapshot(p,kind,data):
    shots=[];clock=0.;fps=int(data.get('fps') or 30)
    raw=data.get('moments' if kind=='story' else 'segments' if kind=='music' else 'shots') or []
    for i,s in enumerate(raw):
        if kind=='show':a=clock;b=a+(s['end_frame']-s['start_frame'])/fps;clock=b;label=f"Shot {i+1} · {float(s.get('zoom') or 1):.1f}×"
        elif kind=='music':
            from core.camera_types import kind as camera_kind
            a=float(s['master_start_sec']);b=a+float(s['duration_sec']);label=f'{i+1:02d} · '+('Photo' if s.get('media_kind')=='photo' else {'fixed':'Fixed','moving':'Moving','360':'360'}[camera_kind(p,s)])
            if s.get('spherical_shot'):label+=' · '+str(s['spherical_shot'].get('label') or s['spherical_shot'].get('type') or 'View')
        else:a=float(s['start']);b=float(s['end']);label=', '.join(s.get('shows') or []) if kind=='podcast' else Path((s.get('pictures') or [{}])[0].get('path') or '').stem
        shots.append({'index':i,'start':a,'end':b,'label':label or f'Shot {i+1}'})
    bounds=[]
    for i in range(1,len(shots)):
        left,right=shots[i-1],shots[i];lo=left['start']+MIN;hi=right['end']-MIN
        if kind=='music':
            l,r=raw[i-1],raw[i];at=right['start']
            if r.get('media_kind')!='photo':lo=max(lo,at-float(r['clip_start_sec']))
            if l.get('media_kind')!='photo':hi=min(hi,at+duration(l)-float(l['clip_start_sec'])-float(l['duration_sec']))
        bounds.append({'index':i,'at':right['start'],'min':lo,'max':hi})
    return {'project_id':str(p.folder),'kind':kind,'revision':revision(data),'shots':shots,'boundaries':bounds,'fps':fps}

def roll(data,kind,index,at):
    raw=data['moments' if kind=='story' else 'segments' if kind=='music' else 'shots'];l,r=raw[index-1:index+1]
    if kind=='show':
        fps=int(data.get('fps') or 30);old=sum((s['end_frame']-s['start_frame'])/fps for s in raw[:index]);delta=round((at-old)*fps)
        l['end_frame']+=delta;r['start_frame']+=delta
        l['end']=l['end_frame']/fps;r['start']=r['start_frame']/fps
        # Words are reassigned from the immutable source clock after the roll.
        for s in (l,r):s['words']=[w['index'] for w in data.get('words',[]) if s['start_frame']/fps<=float(w['start'])<s['end_frame']/fps and 'index' in w]
    elif kind=='music':
        delta=at-float(r['master_start_sec']);l['duration_sec']=round(float(l['duration_sec'])+delta,6);r['duration_sec']=round(float(r['duration_sec'])-delta,6);r['master_start_sec']=at;r['clip_start_sec']=0.0 if r.get('media_kind')=='photo' else round(float(r['clip_start_sec'])+delta,6)
        for s in (l,r):
            for key in ('frame_count','master_end_sec'):s.pop(key,None)
    else:
        if kind=='story':
            lp,rp=one_to_one(l),one_to_one(r);delta=at-float(r['start'])
            if lp:resize_picture(lp,at-float(l['start']),'end')
            if rp:resize_picture(rp,float(r['end'])-at,'start')
        l['end']=at;r['start']=at;data.update(dirty=True,revision=int(data.get('revision',0))+1)

def validated_shot_keyframes(raw, duration, projection_preset="linear"):
    from core.camera_moves import normalize_recorded_samples, MAX_RECORDED_YAW_RATE_DEG_PER_SEC
    if not isinstance(raw, list) or not 2 <= len(raw) <= 32:
        raise ValueError('Use between 2 and 32 movement keyframes')
    from core.spherical_view import normalize_projection_preset
    preset=normalize_projection_preset(projection_preset)
    lo,hi=(70,100) if preset=='dewarp' else (30,170) if preset in ('megaview','ultrawide','crystal_ball') else (30,110)
    previous = None
    for frame in raw:
        if not isinstance(frame, dict) or set(frame) != {'t','yaw','pitch','fov'}:
            raise ValueError('Each keyframe needs time, yaw, pitch and field of view')
        if any(type(frame[k]) not in (int,float) or not math.isfinite(frame[k]) for k in frame):
            raise ValueError('Use finite movement keyframe values')
        t,yaw,pitch,fov = (frame[k] for k in ('t','yaw','pitch','fov'))
        if not (0 <= t <= duration+1e-5 and -360 <= yaw <= 360 and -45 <= pitch <= 45 and lo <= fov <= hi):
            raise ValueError('Movement keyframes must stay inside this shot and its normal camera view')
        if previous is not None:
            dt=t-previous['t']
            if dt<=0 or abs((yaw-previous['yaw']+180)%360-180)>MAX_RECORDED_YAW_RATE_DEG_PER_SEC*dt+1e-6:
                raise ValueError('Order keyframes by time and keep camera turns below 40 degrees per second')
        previous=frame
    if abs(raw[0]['t'])>1e-6 or abs(raw[-1]['t']-duration)>1e-5:
        raise ValueError('Keyframes must include the start and end of this shot')
    return normalize_recorded_samples(raw)


def foreground_edit(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        from core.review_previews import PRIORITY
        with PRIORITY.foreground():
            return fn(*args, **kwargs)
    return wrapped

def register_edit_timeline(app,project,invalidate):
    def load(kind):
        p=project();path=document_path(p,kind)
        from server.document_cache import read
        return p,path,read(path,mutable=request.method!='GET',shallow_segments=request.endpoint in ('patch_music_shot','preview_music_shot'))
    @app.get('/api/v1/edit/timeline')
    def get_timeline():
        try:
            p,_,data=load(request.args.get('kind','show'));return jsonify(snapshot(p,request.args.get('kind','show'),data))
        except (OSError,ValueError,KeyError) as e:return jsonify(error={'message':str(e)}),400
    @app.patch('/api/v1/edit/timeline')
    @foreground_edit
    def change_timeline():
        body=request.get_json(silent=True) or {};kind=body.get('kind','show')
        try:
            with LOCK:
                p,path,data=load(kind)
                if app.config.get('MONTARA_EDIT_BUSY',lambda:False)():return jsonify(error={'message':'Wait for the current render to finish.'}),409
                if body.get('project_id')!=str(p.folder) or body.get('revision')!=revision(data):return jsonify(error={'message':'The edit changed. Reopen this timeline.'}),409
                # Programme renders capture their plan; never allow a racing write to replace a newer edit.
                if kind in ('podcast','story') and app.config.get('MONTARA_PROGRAM_BUSY',lambda *_:False)(p,kind):return jsonify(error={'message':'Wait for the preview to finish.'}),409
                doc=snapshot(p,kind,data);i=int(body['index']);bound=next((b for b in doc['boundaries'] if b['index']==i),None)
                at=float(body['at'])
                if not math.isfinite(at):raise ValueError('Choose a finite time')
                at=round(at*doc['fps'])/doc['fps']
                if not math.isfinite(at) or bound is None or at<bound['min']-1e-7 or at>bound['max']+1e-7:raise ValueError('Keep this cut between its neighbouring shots and inside the source footage')
                before=copy.deepcopy(data);roll(data,kind,i,at);atomic_write_json(path,data)
                key='moments' if kind=='story' else 'segments' if kind=='music' else 'shots'
                invalidate(p);record(p,f'{kind}.cut.moved',before={'shots':before[key][i-1:i+1]},after={'shots':data[key][i-1:i+1]},evidence={'boundary':i,'at':at,'revision':revision(data)})
                return jsonify(snapshot(p,kind,data))
        except (OSError,ValueError,KeyError,TypeError,IndexError) as e:return jsonify(error={'message':str(e)}),400

    def current_music_shot(p,data,index):
        s=data['segments'][index];platform=data.get('platform') or p.data.get('settings',{}).get('wizard',{}).get('platform') or 'reel'
        if platform == 'reel':
            from core.stages.edit import registered_video_sources, recover_legacy_reel_identities
            registered=registered_video_sources(p)
            if registered:
                current={'platform':'reel','segments':[copy.deepcopy(s)]}
                recover_legacy_reel_identities(current,registered)
                s=current['segments'][0]
        from core.stabilization import resolved
        return resolved(p,s),platform

    def music_choices(p,data,index):
        from core.shot_review import _review_candidate_pool,_candidate_covers_slot
        from core.stages.cut import load_coverage
        s,platform=current_music_shot(p,data,index)
        try:pool,_=_review_candidate_pool(load_coverage(p),data['segments'],s,platform)
        except (OSError,ValueError,KeyError):pool=[]
        from core.stabilization import resolved
        out=[s];seen={(str(s.get('clip_path')),json.dumps(s.get('spherical_shot'),sort_keys=True))}
        for c in pool:
            if c.get('spherical_shot') and c.get('projection') not in ('equirect','raw_insv'):continue
            if c.get('spherical_shot') or c.get('projection') in ('equirect','raw_insv'):
                record=next((r for r in p.data.get('inputs',{}).get('videos',[]) if r.get('path') in (c.get('source_path'),c.get('path'),c.get('clip_path'))),None)
                if record and (p.data.get('settings',{}).get('edit',{}).get('camera_types') or {}).get(record['path'])!='360' and (record.get('probe') or {}).get('projection') not in ('equirect','raw_insv') and record.get('projection') not in ('equirect','raw_insv'):continue
            if not _candidate_covers_slot(c,s,platform):continue
            path=c.get('path') or c.get('clip_path') or c.get('source_path')
            if not path:continue
            candidate={**s,'clip_path':path,'source_path':c.get('source_path') or path,'filename':c.get('filename') or Path(path).name,'clip_start_sec':float(s['master_start_sec'])-float(c.get('offset_sec') or 0) if platform=='youtube' else float(c.get('clip_start_sec') or 0),'clip_offset_sec':float(c.get('offset_sec') or 0)}
            from core.stages.edit import bind_segment_source
            candidate=bind_segment_source(candidate,c)
            for key in ('proxy_path','spherical_source_path','spherical_shot','reel_framing','projection','flat_framing','stage_performers','performer_view','performer_evidence','motion','manual_view','performer_view_name','motion_enabled','stabilization'):
                candidate.pop(key,None)
                if key!='stabilization' and c.get(key) is not None:candidate[key]=c[key]
            if candidate.get('media_kind')=='photo':
                candidate.update(clip_start_sec=0.0, motion_enabled=True, playback_speed=1.0)
                candidate.pop('motion',None)
            if candidate.get('projection') in ('equirect','raw_insv') and not candidate.get('spherical_shot'):candidate['spherical_shot']={'type':'manual','yaw':0,'pitch':0,'fov':95,'projection_preset':'normal'}
            key=(path,json.dumps(candidate.get('spherical_shot'),sort_keys=True))
            if key in seen:continue
            try:
                if candidate.get('media_kind')=='photo':
                    if not Path(path).is_file():continue
                elif candidate['clip_start_sec']<0 or candidate['clip_start_sec']+float(s['duration_sec'])>duration(candidate)+.02:continue
            except (OSError,ValueError):continue
            seen.add(key);out.append(resolved(p,candidate))
        return out
    @app.post('/api/v1/settings/video-light')
    def configure_video_light():
        body=request.get_json(silent=True) or {}
        try:
            with LOCK:
                p=project()
                if body.get('project_id')!=str(p.folder):return jsonify(error={'message':'Reopen this project'}),409
                if not isinstance(body.get('enabled'),bool):raise ValueError('Choose automatic light on or off')
                if app.config.get('MONTARA_EDIT_BUSY',lambda:False)():return jsonify(error={'message':'Wait for the current render'}),409
                p.data.setdefault('settings',{}).setdefault('edit',{}).setdefault('video_light',{})['enabled']=body['enabled']
                p.save();invalidate(p)
                return jsonify(enabled=body['enabled'])
        except (OSError,ValueError,TypeError) as e:return jsonify(error={'message':str(e)}),400

    @app.get('/api/v1/edit/native-recipe')
    def native_recipe():
        try:
            p,_,data=load('music')
            if request.args.get('project_id')!=str(p.folder):return jsonify(error={'message':'Reopen this project'}),409
            if (data.get('platform') or p.data.get('settings',{}).get('wizard',{}).get('platform'))!='youtube':raise ValueError('Native export is currently available for Stage')
            records=p.data.get('inputs',{}).get('videos',[])
            keys={str(r['path']):i for i,r in enumerate(records)}
            keys.update({str(r.get('normalized',{}).get('path')):i for i,r in enumerate(records) if r.get('normalized',{}).get('path')})
            segments=[]
            from core.video_light import settings as light_settings
            from core.stabilization import resolved
            for raw in data.get('segments') or []:
                raw=resolved(p,raw)
                source=str(raw.get('source_path') or raw.get('clip_path') or '')
                index=keys.get(source)
                if index is None:raise ValueError('This edit contains a source without a registered original')
                item={k:raw[k] for k in ('clip_start_sec','duration_sec','master_start_sec','playback_speed','spherical_shot','motion','motion_enabled','flat_framing','projection','manual_view','insv_fov','stabilization') if k in raw}
                item['source']=index
                light=light_settings(p,raw)
                if light is not None:item['video_light']=light
                segments.append(item)
            import subprocess,os
            sha=os.environ.get('MONTARA_ENGINE_SHA') or subprocess.check_output(['git','-C',str(Path(__file__).resolve().parents[1]),'rev-parse','HEAD'],text=True).strip()
            from core.native_export_policy import optional_fallbacks, optional_paths
            fallbacks=optional_fallbacks(p,data.get('segments') or [],records)
            used={s['source'] for s in segments} | {s['source'] for choices in fallbacks.values() for s in choices}
            optional=optional_paths(p,data.get("segments") or [])
            return jsonify(version=1,engine=sha,revision=revision(data),platform='youtube',sources=[{'key':i,'path':r['path'],'optional':str(r['path']) in optional,'role':'insert' if str(r['path']) in optional else 'camera'} for i,r in enumerate(records) if i in used],segments=segments,fallbacks=fallbacks)
        except (OSError,ValueError,KeyError) as e:return jsonify(error={'message':str(e)}),400

    @app.get('/api/v1/edit/native-source/<int:index>')
    def native_source(index):
        from flask import send_file
        try:
            p,_,data=load('music')
            if request.args.get('project_id')!=str(p.folder):return jsonify(error={'message':'Reopen this project'}),409
            if request.args.get('revision')!=revision(data):return jsonify(error={'message':'The edit changed. Retry the export.'}),409
            records=p.data.get('inputs',{}).get('videos',[])
            if not 0<=index<len(records):raise ValueError('Choose a camera source')
            target=Path(records[index]['path'])
            if target.name.lower().endswith('.small.mp4'):raise ValueError('Reconnect the original on your computer')
            return send_file(target,conditional=True)
        except (OSError,ValueError,KeyError) as e:return jsonify(error={'message':str(e)}),400

    @app.get('/api/v1/edit/native-master')
    def native_master():
        from flask import send_file
        try:
            p,_,data=load('music')
            if request.args.get('project_id')!=str(p.folder):return jsonify(error={'message':'Reopen this project'}),409
            if request.args.get('revision')!=revision(data):return jsonify(error={'message':'The edit changed. Retry the export.'}),409
            target=Path(p.data.get('inputs',{}).get('master',{}).get('path') or '')
            if not target.is_file():raise ValueError('The master is unavailable')
            return send_file(target,conditional=True)
        except (OSError,ValueError,KeyError) as e:return jsonify(error={'message':str(e)}),400

    @app.post('/api/v1/settings/stage-performers')
    def set_stage_performers():
        body=request.get_json(silent=True) or {}
        try:
            from core.stage_performers import validate_activity
            with LOCK:
                p=project()
                if p is None or body.get('project_id')!=str(p.folder):
                    return jsonify(error={'message':'Reopen this project'}),409
                if app.config.get('MONTARA_EDIT_BUSY',lambda:False)():
                    return jsonify(error={'message':'Wait for the current render'}),409
                activity=validate_activity(body.get('activity'))
                master=str((p.data.get('inputs',{}).get('master') or {}).get('path') or '')
                if activity and body.get('master')!=master:
                    return jsonify(error={'message':'Activity belongs to another song'}),409
                edit=p.data.setdefault('settings',{}).setdefault('edit',{})
                edit['performer_rotation']=True
                if activity:edit['instrument_activity']=activity
                else:edit.pop('instrument_activity',None)
                p.save()
                return jsonify(enabled=True,activity=bool(activity))
        except (OSError,ValueError,TypeError,AttributeError) as e:
            return jsonify(error={'message':str(e)}),400

    @app.get('/api/v1/edit/shot')
    @foreground_edit
    def get_music_shot():
        try:
            p,_,data=load('music');i=int(request.args['index'])
            if not 0<=i<len(data['segments']):raise ValueError('Choose an existing shot')
            choices=music_choices(p,data,i)
            from core.camera_types import kind as camera_kind
            records=p.data.get('inputs',{}).get('videos',[])
            def label(c):
                if c.get('media_kind')=='photo':
                    photos=[r for r in records if r.get('media_kind')=='photo']
                    number=next((j+1 for j,r in enumerate(photos) if r.get('path')==c.get('source_path')),None)
                    return 'Photo '+str(number) if number is not None else 'Photo'
                number=next((j+1 for j,r in enumerate(records) if r.get('path')==c.get('source_path')),None)
                return ('Camera '+str(number).zfill(2)+' · ' if number is not None else '')+{'360':'360','fixed':'Fixed','moving':'Moving'}[camera_kind(p,c)]+(' · '+str(c['spherical_shot'].get('label') or 'View') if c.get('spherical_shot') else '')
            from core.video_light import settings as light_settings, DEFAULT
            from core.stages.export import _shot_requires_runtime_motion
            # The checkbox describes visible animation, not the mere presence
            # of a recipe or a stale true flag. A full-static Ken Burns recipe
            # MUST NOT be shown as moving.
            def effective_motion(shot):
                if shot.get('motion_enabled') is False:
                    return False
                if shot.get('spherical_shot'):
                    return _shot_requires_runtime_motion(shot['spherical_shot'])
                if shot.get('flat_framing'):
                    return True  # legacy/export applies its 14% crop motion
                motion=shot.get('motion') or {}
                if motion.get('type')=='ken_burns':
                    return any(abs(float(motion.get(b,default))-float(motion.get(a,default)))>.01
                               for a,b,default in (
                                   ('zoom_start','zoom_end',1.),
                                   ('pan_x_start','pan_x_end',.5),
                                   ('pan_y_start','pan_y_end',.5)))
                if motion.get('type')=='zoom_crop':
                    return False
                # Export has an explicit-True safety animation for flat shots
                # that did not have any motion recipe before.
                return shot.get('motion_enabled') is True
            segment = data['segments'][i]
            movement_active = effective_motion(segment)
            saved_views=p.data.get('settings',{}).get('edit',{}).get('saved_musician_views') or {}
            return jsonify(draft_preview=True,stabilization_supported=True,stabilization=choices[0].get('stabilization') is True,saved_views=[
                {'name':name,'source_path':source,'spherical_shot':view.get('spherical_shot'),'flat_framing':view.get('flat_framing'),'motion_enabled':view.get('motion_enabled') is True}
                for source,names in saved_views.items() for name,view in names.items()
            ],performers=data['segments'][i].get('stage_performers') or [],performer_view=data['segments'][i].get('performer_view'),performer_evidence=data['segments'][i].get('performer_evidence'),playback_speed=float(data['segments'][i].get('playback_speed',1.0)),movement=movement_active,reel_contain=p.data.get('settings',{}).get('wizard',{}).get('reel_aspect')=='mix' or (p.data.get('settings',{}).get('wizard',{}).get('reel_aspect')=='mix_vertical_horizontal' and data['segments'][i].get('reel_mix_treatment')=='horizontal'),project_id=str(p.folder),revision=revision(data),platform=data.get('platform') or p.data.get('settings',{}).get('wizard',{}).get('platform'),pose=data['segments'][i].get('spherical_shot') or {},framing=data['segments'][i].get('flat_framing') or {'zoom':1,'x':.5,'y':.5},light=light_settings(p,choices[0]) or {**DEFAULT,'auto':False},choices=[{'label':label(c),'spherical':bool(c.get('spherical_shot')),'kind':('photo' if c.get('media_kind')=='photo' else camera_kind(p,c)),'stabilization':c.get('stabilization') is True,'source_path':str(c.get('source_path') or c.get('clip_path') or ''),'pose':c.get('spherical_shot') or {},'framing':c.get('flat_framing') or {'zoom':1,'x':.5,'y':.5},'movement':effective_motion(c),'light':light_settings(p,c) or {**DEFAULT,'auto':False}} for c in choices])
        except (OSError,ValueError,KeyError,IndexError) as e:return jsonify(error={'message':str(e)}),400
    @app.patch('/api/v1/edit/shot')
    @foreground_edit
    def patch_music_shot():
        return music_shot_operation(preview=False)

    @app.post('/api/v1/edit/shot/preview')
    @foreground_edit
    def preview_music_shot():
        # Draft pixels follow the same validation and transformation as Save.
        # A preview must never write project metadata or register a saved view.
        return music_shot_operation(preview=True)

    def music_shot_operation(*, preview):
        body=request.get_json(silent=True) or {}
        try:
            with LOCK:
                p,path,data=load('music')
                if app.config.get('MONTARA_EDIT_BUSY',lambda:False)():return jsonify(error={'message':'Wait for the current render to finish.'}),409
                from server.document_cache import file_revision
                if body.get('project_id')!=str(p.folder) or body.get('revision')!=file_revision(path):return jsonify(error={'message':'The edit changed. Reopen this shot.'}),409
                i=int(body['index']);choice=int(body['choice'])
                if not 0<=i<len(data['segments']):raise ValueError('Choose an existing shot')
                automatic=body.get('automatic_edit',False)
                if type(automatic) is not bool:raise ValueError('Choose an automatic edit or a manual edit')
                if automatic:
                    if any(key in body for key in ('remember_musician','selected_musician_view','performer_roles')):
                        raise ValueError('Automatic editing cannot change saved musician views')
                    from server.automatic_director import human_boundary
                    if i<human_boundary(p,data):return jsonify(error={'message':'This part contains saved human edits; keep it unchanged.'}),409
                if any(key in body for key in ('camera_motion','automatic_evidence')) and not automatic:
                    raise ValueError('Automatic direction requires its protected edit mode')
                choices=music_choices(p,data,i)
                if not 0<=choice<len(choices):raise ValueError('Choose one of this shot’s cameras')
                if body.get('apply_to_source') is not False and body.get('apply_to_source') is not None:
                    raise ValueError('Only one shot can be edited at a time')
                component=body.get('edit_component','all')
                if component not in ('all','framing','light','movement'):raise ValueError('Choose framing, light or movement')
                if component=='light' and choice!=0:raise ValueError('Choose the camera in Framing first')
                if component == 'movement' and (choice != 0 or body.get('apply_to_source') or any(
                    key in body for key in ('video_light', 'performer_roles', 'remember_musician')
                )):
                    raise ValueError('Movement applies only to this shot')
                if component=='framing' and 'video_light' in body:raise ValueError('Save light separately from framing')
                # A manually edited shot is an immutable boundary: never
                # redistribute the initial auto-generated edit from here.
                untouched_segments = tuple(data['segments'])
                before=data['segments'][i];s=copy.deepcopy(choices[choice])
                playback_speed=float(body.get('playback_speed',before.get('playback_speed',1.0)))
                if not math.isfinite(playback_speed) or not .5<=playback_speed<=2.0:raise ValueError('Choose a shot speed between 0.5x and 2x')
                s['playback_speed']=1.0 if s.get('media_kind')=='photo' else round(playback_speed,3)
                movement=body.get('movement',before.get('motion_enabled',True))
                if not isinstance(movement,bool):raise ValueError('Movement must be a checkbox value')
                # Switching camera never reuses the previous camera's animated
                # pose. Preserve the selected candidate's motion state unless
                # the user explicitly changed the Movement checkbox.
                s['motion_enabled']=movement
                from core.camera_types import kind as camera_kind
                # A resolved preview value is not an authored override.
                # Preserve manual intent only for the same camera.
                stabilization=body.get(
                    'stabilization',
                    before.get('stabilization') if choice == 0 else None
                )
                if stabilization is not None and type(stabilization) is not bool:raise ValueError('Choose stabilization on or off')
                if stabilization and (s.get('media_kind')=='photo' or camera_kind(p,s)!='moving'):
                    raise ValueError('Stabilization is only available for moving cameras')
                if s.get('media_kind')!='photo' and camera_kind(p,s)=='moving' and stabilization is not None:
                    s['stabilization']=stabilization
                else:s.pop('stabilization',None)

                if (component == 'movement' and movement
                        and not s.get('spherical_shot') and not s.get('flat_framing')):
                    motion=s.get('motion') or {}
                    def changes(a,b,default):
                        return abs(float(motion.get(a,default))-float(motion.get(b,default)))>.01
                    visible=(motion.get('type')=='ken_burns' and (
                        changes('zoom_start','zoom_end',1.)
                        or changes('pan_x_start','pan_x_end',.5)
                        or changes('pan_y_start','pan_y_end',.5)))
                    if not visible:
                        # A manual checkbox must always produce a visible move
                        # even if the generated plan had a still/fallback recipe.
                        s.pop('motion',None)
                if component != 'light':
                    for field in ('motion', 'spherical_shot'):
                        for key in ('continuity_duration_sec', 'continuity_offset_sec'):
                            (s.get(field) or {}).pop(key, None)
                if s.get('spherical_shot'):
                    if component == 'movement' or not movement:
                        pose=s['spherical_shot']
                        pose['runtime_motion_enabled']=movement
                        # A 360 still view can have no motion recipe at all.
                        # Re-enabling the checkbox must start a gentle move,
                        # rather than merely setting a flag with no effect.
                        if component == 'movement' and movement:
                            from core.stages.export import _shot_requires_runtime_motion
                            if not _shot_requires_runtime_motion(pose):
                                if pose.get('type') == 'planet':
                                    pose['spin_deg_per_sec']=0.3
                                else:
                                    if pose.get('type') == 'recorded_move' and not pose.get('curve'):
                                        pose['type']='manual'
                                        pose['shot_id']='manual'
                                    pose['hold_motion_rate_deg_per_sec']=0.3 if i%2 else -0.3
                if component in ('all','framing') and s.get('spherical_shot'):
                    pose=s['spherical_shot']
                    authored_pose = {key:float(pose.get(key) or (95 if key=='fov' else 0))
                                     for key in ('yaw','pitch','fov')}
                    # Stored 360 views may use 0..360 degrees even though
                    # the editor slider displays -180..180. Both describe
                    # the SAME view; do not mistake 200° for a custom angle.
                    from core.spherical_view import normalize_projection_preset
                    preset=normalize_projection_preset(pose.get('projection_preset'),pose.get('type',''))
                    fov_bounds=(220,300) if preset=='tiny_planet' else (70,100) if preset=='dewarp' else (30,170) if preset in ('megaview','ultrawide','crystal_ball') else (30,110)
                    for key,lo,hi in [('yaw',-360,360),('pitch',-45,45),('fov',*fov_bounds)]:
                        value=float(body.get(key,pose.get(key) or (95 if key=='fov' else 0)))
                        if not math.isfinite(value) or not lo<=value<=hi:raise ValueError('Choose a valid camera viewpoint')
                        pose[key]=value
                    changed_pose=(
                        abs((float(pose['yaw'])-authored_pose['yaw']+180)%360-180)>0.001
                        or any(abs(float(pose[key])-authored_pose[key])>0.001
                               for key in ('pitch','fov')))
                    if not changed_pose:
                        # Preserve the exact authored representation and label.
                        pose['yaw']=authored_pose['yaw']
                    # Selecting an existing singer/pianist/other 360 preset is
                    # NOT a custom camera pose. Preserve its authored yaw,
                    # pitch, FOV, type and instrument label as selected.
                    if changed_pose:
                        pose.update(type='manual',
                                    shot_id='manual',label='Custom view')
                        pose.pop('movement',None)
                    pose['runtime_motion_enabled']=movement
                    if changed_pose:
                        if movement:
                            pose['hold_motion_rate_deg_per_sec'] = (0.3 if i % 2 else -0.3)
                        else:
                            pose.pop('hold_motion_rate_deg_per_sec',None)
                    s['manual_view']=True
                elif component in ('all','framing'):
                    from core.flat_framing import validate
                    s['flat_framing']=validate(body.get('flat_framing') or {'zoom':1,'x':.5,'y':.5})
                    s['manual_view']=True
                if 'motion_keyframes' in body:
                    if component != 'framing' or not s.get('spherical_shot'):
                        raise ValueError('Movement keyframes belong to one 360 shot')
                    frames = body['motion_keyframes']
                    if frames == []:
                        s['spherical_shot'].pop('curve',None)
                        s['spherical_shot'].update(type='manual',shot_id='manual')
                    else:
                        curve=validated_shot_keyframes(frames,float(s['duration_sec']),s['spherical_shot'].get('projection_preset','linear'))
                        s['spherical_shot'].update(type='recorded_move',shot_id='recorded_move',
                            curve=curve,runtime_motion_enabled=movement)
                        s['spherical_shot'].pop('hold_motion_rate_deg_per_sec',None)
                if 'video_light' in body:
                    from core.video_light import validate as validate_light
                    light=validate_light(body['video_light'])
                    if body.get('light_scope','shot') != 'shot':
                        raise ValueError('Lighting changes apply to this shot only')
                    s['video_light']=light
                from core.stages.edit import validate_plan_camera_source_consistency, registered_video_sources
                data['segments'][i]=s
                validate_plan_camera_source_consistency({"segments": [s]}, sources=registered_video_sources(p))
                if body.get('performer_roles') is not None:
                    raise ValueError('Use Mark as musician to save an individual view')
                if body.get('selected_musician_view'):
                    name = str(body['selected_musician_view']).strip()
                    source = str(s.get('source_path') or s.get('clip_path') or '')
                    saved = (p.data.get('settings',{}).get('edit',{})
                             .get('saved_musician_views',{}).get(source,{})
                             .get(name))
                    if not isinstance(saved,dict):
                        raise ValueError('This saved musician view is unavailable on the selected camera')
                    # Restore that view in ONE shot, using its authored pose,
                    # not the previous camera's 360 orientation or crop.
                    for key in ('spherical_shot','flat_framing'):
                        s.pop(key,None)
                        if saved.get(key) is not None:
                            s[key] = copy.deepcopy(saved[key])
                    s['manual_view'] = True
                    s['performer_view_name'] = name
                    s['motion_enabled'] = saved.get('motion_enabled') is True
                if body.get('remember_musician'):
                    name=str(body['remember_musician']).strip()
                    if not 1<=len(name)<=40 or any(ord(ch)<32 or ch in '<>' for ch in name):
                        raise ValueError('Enter a musician name (up to 40 characters)')
                    source=str(s.get('source_path') or s.get('clip_path') or '')
                    # A named reusable view is metadata, not a new edit-plan
                    # distribution. It never changes any other shot.
                    remembered = {
                        'name': name,
                        'source_path': source,
                        'spherical_shot': copy.deepcopy(s.get('spherical_shot')),
                        'flat_framing': copy.deepcopy(s.get('flat_framing')),
                        'motion_enabled': bool(s.get('motion_enabled')),
                    }
                    if not preview:
                        settings=p.data.setdefault('settings',{}).setdefault('edit',{})
                        views=settings.setdefault('saved_musician_views',{})
                        views.setdefault(source,{})[name]=remembered
                        s['performer_view_name']=name
                        p.save()
                # Never allow a hidden helper or downstream library to mutate
                # another saved shot. Single-shot updates are a hard invariant.
                for j,old in enumerate(untouched_segments):
                    if j!=i and data['segments'][j]!=old:
                        raise ValueError('A shot edit attempted to change another shot')
                for key in ('camera_usage','spherical_shot_usage'):data.pop(key,None)
                assert all(data['segments'][j] == old for j,old in enumerate(untouched_segments) if j != i)
                if automatic:
                    from core.stages.edit import _valid_motion_recipe
                    motion=body.get('camera_motion')
                    if motion is not None:
                        allowed={'type','movement','zoom_start','zoom_end','pan_x_start','pan_x_end','pan_y_start','pan_y_end','enforce_top_edge','library_version','speed_factor'}
                        if (not isinstance(motion,dict) or set(motion)-allowed or motion.get('type')!='ken_burns'
                                or type(motion.get('enforce_top_edge')) is not bool or motion.get('library_version')!=1
                                or not _valid_motion_recipe(motion)):
                            raise ValueError('Choose one supported camera movement')
                        for key in ('zoom_start','zoom_end','pan_x_start','pan_x_end','pan_y_start','pan_y_end','speed_factor'):
                            value=motion.get(key)
                            lo,hi=(1,1.38) if key.startswith('zoom') else (.25,2) if key=='speed_factor' else (0,1)
                            if type(value) not in (int,float) or not math.isfinite(value) or not lo<=value<=hi:
                                raise ValueError('Camera movement exceeds its safe range')
                        s['motion']=copy.deepcopy(motion);s.pop('flat_framing',None);s['motion_enabled']=True
                    else:s.pop('motion',None)
                    evidence=body.get('automatic_evidence') or {'version':1}
                    if not isinstance(evidence,dict) or evidence.get('version')!=1 or len(json.dumps(evidence,allow_nan=False))>2048:
                        raise ValueError('Invalid automatic direction evidence')
                    if evidence.get('source_identity',s.get('source_path'))!=s.get('source_path'):
                        raise ValueError('Direction evidence belongs to another source')
                    s['automatic_direction']=copy.deepcopy(evidence);s['manual_view']=False;s.pop('director_quality',None)
                if not preview:
                    from server.document_cache import write as write_document
                    write_document(path,data)
                    record(p,'music.camera.corrected',{k:v for k,v in before.items() if k!='director_quality'} if automatic else before,s,method='automatic' if automatic else 'human',evidence={'shot':i})
                    return jsonify(snapshot(p,'music',data))
                # The normal review pipeline resolves landmarks, layout,
                # continuity and light. Do the same on the in-memory plan.
                # Snapshot project settings so concurrent UI changes cannot
                # alter this draft while it renders outside the edit lock.
                from core.project import Project
                from core.shot_review import _review_segment
                from core.shot_continuity import continuous_views
                from core.video_light import settings as review_light
                draft_project=Project(p.folder,copy.deepcopy(p.data))
                platform=data.get('platform') or p.data.get('settings',{}).get('wizard',{}).get('platform')
                if platform not in ('youtube','reel'):
                    raise ValueError('Draft preview is limited to Stage and Reel')
                segments=[_review_segment(draft_project,v) for v in data['segments']]
                if platform=='reel':
                    for v in segments:
                        v['review_canvas']='reel'
                        v['review_layout']=draft_project.data.get('settings',{}).get('wizard',{}).get('reel_aspect','9:16')
                draft=continuous_views(segments,preserve_authored=platform=='youtube')[i]
                light=review_light(draft_project,draft)
                if light is not None:draft['video_light']=light
                if not 0<float(draft['duration_sec'])<=30:
                    raise ValueError('Full-shot draft preview is limited to 30 seconds')
                draft['review_full_shot']=True
            # Cache keys include the exact authored crop, movement, source,
            # timing and audio. No temporary edit-plan rewrite.
            from core.review_previews import render_preview
            from flask import send_file
            import subprocess
            try:
                result=render_preview(draft_project,i,draft)
            except (OSError,RuntimeError,ValueError,subprocess.SubprocessError):
                return jsonify(error={'message':'Could not render this draft preview'}),500
            return send_file(result,mimetype='video/mp4',conditional=True)
        except (OSError,ValueError,KeyError,TypeError,IndexError) as e:return jsonify(error={'message':str(e)}),400

    @app.get('/api/v1/edit/shot/frame')
    @foreground_edit
    def music_shot_frame():
        import subprocess,io
        from flask import send_file
        from core.ffmpeg import tool_status
        try:
            p,_,data=load('music')
            if request.args.get('revision')!=revision(data):return jsonify(error={'message':'Reopen this camera shot'}),409
            i=int(request.args['index']);choice=int(request.args.get('choice',0))
            if i<0 or choice<0:raise ValueError('Choose a camera shot')
            shot=current_music_shot(p,data,i)[0] if choice==0 else music_choices(p,data,i)[choice]
            from core.shot_review import _source_for, _spherical_analysis_source
            source=Path(_spherical_analysis_source(p,shot) if shot.get('spherical_shot') else _source_for(shot))
            at=0.0 if shot.get('media_kind')=='photo' else float(shot.get('clip_start_sec') or 0)+float(shot['duration_sec'])/2
            f=str(tool_status().get('ffmpeg_path') or 'ffmpeg')
            filters=[]
            if request.args.get('original')!='1':
                from core.video_light import resolved_profiles, settings as light_settings, validate as validate_light
                from core.stages.export import _color_filter
                if request.args.get('light'):
                    shot={**shot,'video_light':validate_light(json.loads(request.args['light']))}
                spec=light_settings(p,shot)
                color={}
                if spec is not None:
                    # Analysis windows never affect camera grading. Avoid
                    # serializing them 106 times for every frame request.
                    compact=[{k:v for k,v in item.items() if k!='director_quality'} for item in data['segments']]
                    profiles=resolved_profiles(p,compact)
                    color=dict(profiles.get(str(shot.get('clip_path') or ''),{}));color['video_light']=spec
                if color:filters.append(_color_filter(color))
            # A 640px equirectangular image leaves only ~169 pixels for a
            # 95-degree field of view. Preserve the available panorama detail.
            width=3072 if shot.get('spherical_shot') else 960
            filters.append(f"scale=w='min(iw,{width})':h=-2:flags=lanczos")
            stat=source.stat()
            key=hashlib.sha256(json.dumps([str(source),stat.st_size,stat.st_mtime_ns,at,filters]).encode()).hexdigest()
            target=p.cache_dir/'camera_frames'/f'{key}.jpg'
            with _FRAME_LOCKS[int(key[:8],16)%len(_FRAME_LOCKS)]:
                if not target.is_file():
                    image=subprocess.check_output([f,'-v' ,'error','-nostdin',*([] if shot.get('media_kind')=='photo' else ['-ss',str(at)]),'-i',str(source),'-frames:v','1','-vf',','.join(filters),'-f','image2pipe','-vcodec','mjpeg','-q:v','3','-threads','1','-'],timeout=30)
                    if not image:raise ValueError('No decoded frame')
                    target.parent.mkdir(parents=True,exist_ok=True)
                    temporary=target.with_suffix('.tmp')
                    temporary.write_bytes(image);temporary.replace(target)
            return send_file(target,mimetype='image/jpeg')
        except (OSError,ValueError,KeyError,IndexError,StopIteration,subprocess.SubprocessError) as e:return jsonify(error={'message':'Could not load this camera frame'}),400

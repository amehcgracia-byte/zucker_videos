"""Evidence-driven music reframing, independent of camera filename families.

Human edits are boundaries, never training targets to overwrite. Instrument
names come only from confirmed views or audio evidence, not face position.
All authored movement uses the existing approved native renderer vocabulary.
"""
import copy,hashlib,json,math,subprocess
from collections import Counter
from pathlib import Path
import numpy as np

VERSION=2
_HISTORY={}


def _automatic_zoom_limit(project, source):
    """Keep an automatic HD crop above 720 source pixels vertically.

    Analysis frames are only 180 px high and cannot reveal how badly a
    close-up will enlarge the original. Read the registered camera metadata,
    not the analysis proxy's dimensions.
    """
    path=identity(source)
    records=project.data.get('inputs',{}).get('videos') or []
    record=next((item for item in records if path in {
        str(item.get('path') or ''),str((item.get('normalized') or {}).get('path') or '')}),source)
    probe=record.get('probe') or {}
    try:height=int(probe.get('height') or 0)
    except (TypeError,ValueError):height=0
    # Fixed views may receive the renderer's additional 14% motion crop.
    return round(min(2.4,max(1.,height/(720*1.14))),3) if height else 1.3


def _quality_safe_view(view, limit):
    candidate=copy.deepcopy(view)
    framing=candidate['flat_framing']
    if float(framing['zoom'])>limit:
        candidate['requested_zoom']=float(framing['zoom'])
        framing['zoom']=limit
    return candidate


def identity(shot):return str(shot.get('source_path') or shot.get('path') or shot.get('clip_path') or '')


def framing_key(view):
    f=view.get('flat_framing') or {}
    return (round(float(f.get('zoom',1)),1),round(float(f.get('x',.5)),1),round(float(f.get('y',.5)),1))


def human_boundary(project,plan):
    indices=[i for i,s in enumerate(plan['segments']) if s.get('manual_view')]
    history=project.artifacts_dir/'show_decisions.jsonl'
    if history.is_file():
        stat=history.stat();key=str(history);prior=_HISTORY.get(key)
        offset,largest=(prior[1],prior[2]) if prior and prior[0]==stat.st_ino and stat.st_size>=prior[1] else (0,-1)
        with history.open(encoding='utf-8') as file:
            file.seek(offset)
            for line in file:
                event=json.loads(line)
                if event.get('method')=='human' and event.get('action','').startswith('music.'):
                    index=(event.get('evidence') or {}).get('shot')
                    if isinstance(index,int) and 0<=index<len(plan['segments']):largest=max(largest,index)
            _HISTORY[key]=(stat.st_ino,file.tell(),largest)
        while len(_HISTORY)>4:_HISTORY.pop(next(iter(_HISTORY)))
        if largest>=0:indices.append(largest)
    return max(indices,default=-1)+1


def view_library(project,plan):
    views={}
    def add(path,spec,name='',evidence='visual_people'):
        f=spec.get('flat_framing') or {k:spec.get(k,v) for k,v in [('zoom',1),('x',.5),('y',.5)]}
        from core.flat_framing import validate
        f=validate(f)
        if not name and evidence=='human_framing_example' and f['zoom']>2.8:f={**f,'zoom':2.8}
        view={'flat_framing':f,'subject':name or 'performer','evidence':evidence}
        group=views.setdefault(path,[])
        match=next((v for v in group if framing_key(v)==framing_key(view)),None)
        if match is None:group.append(view)
        elif name.lower() in {'flute','flauta','piano','bass','bajo','sax','guitar','drums','dj'}:match['subject']=name
    for path,names in (project.data.get('settings',{}).get('edit',{}).get('saved_musician_views') or {}).items():
        for name,spec in names.items():
            if spec.get('flat_framing'):add(path,spec,name,'human_named_view')
    for s in plan['segments']:
        path=identity(s)
        if s.get('manual_view') and s.get('flat_framing'):add(path,s,s.get('performer_view_name',''),'human_framing_example')
        for person in s.get('stage_performers') or []:
            add(path,person,person.get('role') if person.get('role') not in (None,'unknown') else '', 'visual_people')
    for path,group in views.items():
        # Named examples have priority; retain different scales and focus points.
        selected=[v for v in group if v['evidence']=='human_named_view'][:16]
        remaining=[v for v in group if v not in selected]
        def distance(a,b):
            x,y=a['flat_framing'],b['flat_framing']
            return math.hypot(x['x']-y['x'],x['y']-y['y'])+.20*abs(math.log(x['zoom']/y['zoom']))
        while remaining and len(selected)<16:
            winner=max(remaining,key=lambda v:min((distance(v,w) for w in selected),default=1.))
            selected.append(winner);remaining.remove(winner)
        views[path]=selected
    return views


def crop_score(frames,framing):
    if not len(frames):return {'score':0.,'activity':0.,'dark':1.,'clipped':0.}
    h,w=frames.shape[1:3];z=float(framing.get('zoom',1));size=1/z
    x=max(0.,min(1-size,float(framing.get('x',.5))-size/2));y=max(0.,min(1-size,float(framing.get('y',.5))-size/2))
    crop=frames[:,int(y*h):max(int(y*h)+2,int((y+size)*h)),int(x*w):max(int(x*w)+2,int((x+size)*w))].astype(np.float32)/255
    gray=crop.mean(axis=-1);dark=float((gray<.035).mean());clipped=float((gray>.965).mean())
    exposure=max(0.,1.-1.35*dark-2.*clipped)
    spread=float(np.percentile(gray,85)-np.percentile(gray,15));texture=float(np.mean(np.abs(np.diff(gray,axis=2))))
    activity=float(np.mean(np.abs(np.diff(gray,axis=0)))) if len(gray)>1 else 0.
    # A bright lamp or monitor is not an interesting subject. Penalise large
    # blank/clipped areas independently of average exposure or face presence.
    edge=max(1,round(gray.shape[2]*.15))
    border=np.concatenate([gray[:,:,:edge].reshape(-1),gray[:,:,-edge:].reshape(-1)])
    glare=float((border>.95).mean())
    score=.58*exposure+.23*min(1.,spread/.35)+.19*min(1.,texture/.045)-.28*min(1.,glare/.06)
    from core.shot_quality import _smile_score
    smile=float(_smile_score((crop[len(crop)//2]*255).astype(np.uint8))) if exposure>.45 else 0.
    score+=.06*smile
    delta=np.abs(gray[-1]-gray[0]) if len(gray)>1 else np.zeros_like(gray[0])
    total=float(delta.sum())
    focus_x=float((delta*np.linspace(0,1,delta.shape[1])[None,:]).sum()/total) if total>1e-5 else .5
    focus_y=float((delta*np.linspace(0,1,delta.shape[0])[:,None]).sum()/total) if total>1e-5 else .5
    faces=[]
    if z<=1.1:
        try:
            import cv2
            from core.shot_quality import _EXPRESSION_LOCAL
            detector=_EXPRESSION_LOCAL.detectors[0]
            found=detector.detectMultiScale((gray[len(gray)//2]*255).astype(np.uint8),scaleFactor=1.15,minNeighbors=5,minSize=(18,18))
            faces=[((x+w/2)/gray.shape[2],(y+h/2)/gray.shape[1]) for x,y,w,h in found]
        except (ImportError,AttributeError,ValueError):pass
    return {'score':round(score,4),'activity':round(activity,4),'dark':round(dark,4),'clipped':round(clipped,4),
            'focus_x':round(focus_x,4),'focus_y':round(focus_y,4),'smile':round(smile,4),'edge_glare':round(glare,4),
            **({'face_x':float(np.mean([f[0] for f in faces])),'face_y':float(np.mean([f[1] for f in faces]))} if faces else {})}


def action_details(frames):
    """Find hand/body activity without assigning an instrument or identity."""
    if len(frames)<2:return []
    values=frames.astype(np.float32)/255
    values-=values.mean(axis=(1,2),keepdims=True)
    delta=np.abs(np.diff(values,axis=0)).mean(axis=(0,3))
    h,w=delta.shape
    lower=delta[int(h*.55):int(h*.95)].mean(axis=0)
    width=max(1,w//10);energy=np.convolve(lower,np.ones(width)/width,mode='same')
    allowed=np.arange(round(w*.18),round(w*.82))
    peaks=[]
    for x in sorted(allowed,key=lambda x:energy[x],reverse=True):
        if energy[x]<.008 or (peaks and energy[x]<energy[peaks[0]]*.7):break
        if all(abs(x-p)>w*.22 for p in peaks):peaks.append(x)
        if len(peaks)==2:break
    return [{'flat_framing':{'zoom':2.4,'x':float(x/w),'y':.74},
             'subject':'performance detail','evidence':'visible_lower_body_activity'} for x in peaks]


def repeated_cycle(history,candidate):
    sequence=[*history,candidate]
    return any(len(sequence)>=period*2 and sequence[-period:]==sequence[-2*period:-period] for period in (2,3,4))


def _context(plan,beats,shot):
    start=float(shot['master_start_sec']);end=start+float(shot['duration_sec'])
    events=[e for e in (beats.get('instrument_highlights') or []) if float(e.get('start_sec',0))<end and float(e.get('end_sec',0))>start]
    lead=max(events,key=lambda e:float(e.get('confidence',0)),default={})
    sections=beats.get('sections_sec') or []
    phrase=any(abs(float(t)-start)<=1 for t in sections)
    energy=float(shot.get('music_energy') or .5)
    return {'energy':energy,'phrase':phrase,'lead':lead.get('instrument') if float(lead.get('confidence',0))>=.55 else None}


def _matches(subject,lead):
    aliases={'pianist':['piano','keys','keyboard'],'bassist':['bass','bajo'],'saxophonist':['sax'],'drummer':['drum'],'singer':['vocal','singer'],'guitarist':['guitar']}
    return bool(lead and any(name in subject.lower() for name in aliases.get(lead,[lead])))


def choose(options,history,view_history,context):
    best_quality=max(o['visual']['score'] for o in options)
    viable=[o for o in options if o['visual']['score']>=best_quality-(.36 if o['view']['subject']=='general' else .22)]
    ranked=[]
    for o in viable:
        path=o['source'];view=(path,framing_key(o['view']));visual=o['visual']
        score=visual['score']+.14*min(1.,visual['activity']/.045)
        # A tiny 180 px analysis crop can look sharp even when its 1080p
        # export is visibly blocky. Prefer an equally good wider view.
        score-=.14*max(0.,float(o['view']['flat_framing'].get('zoom',1))-1.)
        score+=.12*float(o.get('director_score',1))
        if context.get('lead') and _matches(o['view']['subject'],context['lead']):score+=.38
        wide=o['view']['subject']=='general'
        score+=.20 if context['phrase'] and wide else 0
        score+=.30*min(1.,context.get('since_wide',0)/20) if wide else 0
        score+=.045 if o['view'].get('evidence')=='human_named_view' else 0
        score-=.19 if history and path==history[-1] else 0
        score-=.34 if len(history)>1 and path==history[-1]==history[-2] else 0
        score-=.42 if repeated_cycle(history[-8:],path) else 0
        current=framing_key(o['view'])
        def same_subject(prior):
            previous=prior[1]
            return prior[0]==path and (previous==current or (min(previous[0],current[0])>=1.6 and math.hypot(previous[1]-current[1],previous[2]-current[2])<.14))
        score-=.22*sum(same_subject(prior) for prior in view_history[-8:])
        score-=.09*history[-10:].count(path)/10
        tie=int(hashlib.sha256(json.dumps([o['at'],path,framing_key(o['view'])]).encode()).hexdigest()[:8],16)/2**32
        ranked.append((score+.025*tie,o))
    return max(ranked,key=lambda row:row[0])[1]


def _movement(shot,view,context,previous,history=()):
    from core.stages.edit import _valid_motion_recipe
    f=view['flat_framing'];shot['flat_framing']=dict(f);shot.pop('motion',None)
    shot['motion_enabled']=False
    # Close framings remain head-safe. Wide views can use native pans without
    # the flat-framing renderer replacing an explicit pan with its default zoom.
    if float(f['zoom'])>1.45 or view['subject']!='general':
        shot['motion_enabled']=context['energy']>.55 and previous!='close_release'
        return 'close_release' if shot['motion_enabled'] else 'held_detail'
    visual=context.get('visual') or {}
    dx=float(context.get('target_x',visual.get('focus_x',.5)))-.5
    dy=float(context.get('target_y',visual.get('focus_y',.5)))-.5
    scores={'full_static':.035}
    if abs(dx)>.04:scores['pan_right_center' if dx>0 else 'pan_left_center']=abs(dx)
    if abs(dy)>.04:scores['pan_down_center' if dy>0 else 'pan_up_center']=abs(dy)
    if context.get('phrase'):scores['zoom_out_center']=.28
    if context.get('energy_delta',0)>.12:scores['zoom_in_center']=.30
    for kind in scores:
        scores[kind]-=.075*list(history[-8:]).count(kind)+(.06 if kind==previous else 0)
    name=max(scores,key=scores.get)
    if name=='full_static':return name
    motion={'type':'ken_burns','movement':name,'zoom_start':1.24,'zoom_end':1.24,
            'pan_x_start':.5,'pan_x_end':.5,'pan_y_start':.5,'pan_y_end':.5,
            'enforce_top_edge':False,'library_version':1,'speed_factor':1.}
    if name.startswith('pan_right'):motion.update(pan_x_start=.15,pan_x_end=.85)
    if name.startswith('pan_left'):motion.update(pan_x_start=.85,pan_x_end=.15)
    if name.startswith('pan_up'):motion.update(pan_y_start=.85,pan_y_end=.15)
    if name.startswith('pan_down'):motion.update(pan_y_start=.15,pan_y_end=.85)
    if name.startswith('zoom_in'):motion.update(zoom_start=1.,zoom_end=1.24)
    if name.startswith('zoom_out'):motion.update(zoom_start=1.24,zoom_end=1.)
    assert _valid_motion_recipe(motion)
    shot.pop('flat_framing',None);shot['motion']=motion;shot['motion_enabled']=True
    return name


def refine(project,plan,coverage,beats,frames,*,start_index=None,progress=lambda *_:None):
    from core.shot_review import _candidate_covers_slot
    from core.stages.edit import bind_segment_source,validate_plan_camera_source_consistency,registered_video_sources
    from core.shot_quality import director_quality_for_segment
    boundary=human_boundary(project,plan) if start_index is None else start_index
    # Caller cannot use a smaller boundary to erase human decisions.
    boundary=max(boundary,human_boundary(project,plan))
    output={**plan,'segments':list(plan['segments'])};library=view_library(project,plan)
    history=[identity(s) for s in plan['segments'][:boundary]]
    view_history=[(identity(s),framing_key(s)) for s in plan['segments'][:boundary]]
    movement=None;changed=[];move_history=[]
    wide_time=next((float(s['master_start_sec']) for s in reversed(plan['segments'][:boundary]) if float((s.get('flat_framing') or {}).get('zoom',1))<=1.1),float(plan['segments'][0]['master_start_sec']))
    for index,original in enumerate(plan['segments']):
        if index<boundary:continue
        # Preserve spherical shots authored by EditStage.
        if (
            original.get('projection') in ('equirect', 'raw_insv')
            or original.get('spherical_shot')
            or original.get('spherical_source_path')
        ):
            history.append(identity(original))
            view_history.append((identity(original), framing_key(original)))
            continue
        start=float(original['master_start_sec']);end=start+float(original['duration_sec']);context=_context(plan,beats,original)
        context['since_wide']=start-wide_time
        options=[]
        for source in coverage.get('sources') or []:
            if source.get('projection') in ('equirect','raw_insv') or not _candidate_covers_slot(source,original,'youtube'):continue
            path=identity(source);quality=director_quality_for_segment(source,start,end)
            if not (source.get('director_quality') or {}).get('windows'):quality['score']=.6
            from core.camera_types import kind as camera_kind
            fixed=camera_kind(project,source)=='fixed'
            group=[{'flat_framing':{'zoom':1.,'x':.5,'y':.5},'subject':'general','evidence':'wide_context'},*library.get(path,[])]
            try:pictures=frames(source,start,end)
            except (OSError,ValueError,subprocess.SubprocessError):continue
            if not len(pictures):continue
            if fixed:group+=action_details(pictures)
            else:group=group[:1]
            zoom_limit=_automatic_zoom_limit(project,source)
            for raw_view in group:
                view=_quality_safe_view(raw_view,zoom_limit)
                visual=crop_score(pictures,view['flat_framing'])
                options.append({'source':path,'record':source,'view':view,'visual':visual,'director_score':quality['score'],'at':start})
        if not options or max(o['visual']['score'] for o in options)<.4:continue
        target=choose(options,history,view_history,context);source=target['record'];path=target['source'];view=target['view']
        s=copy.deepcopy({k:v for k,v in original.items() if k!='director_quality'});s.update(clip_path=source.get('path') or source.get('clip_path') or path,source_path=path,
            clip_start_sec=start-float(source.get('offset_sec') or 0),clip_offset_sec=float(source.get('offset_sec') or 0),confidence=float(source.get('confidence') or 0),filename=source.get('filename') or Path(path).name)
        for key in ('spherical_shot','spherical_source_path','flat_framing','motion','manual_view','performer_view_name','operator_avoidance','reel_framing','projection','stage_performers','performer_view','performer_evidence'):
            s.pop(key,None)
        s=bind_segment_source(s,source)
        # Scores belong to the source analysis. Never duplicate hundreds of
        # measurements into every new shot or send them through the editor.
        s.pop('director_quality',None)
        if source.get('projection'):s['projection']=source['projection']
        context['visual']=target['visual']
        anchors=[o for o in options if o['source']==path and o['view']['subject']!='general']
        if anchors:
            anchor=max(anchors,key=lambda o:o['visual']['score']+(.45 if context['energy']>.55 else .10)*min(1.,o['visual']['activity']/.06))
            context['target_x']=anchor['view']['flat_framing']['x'];context['target_y']=anchor['view']['flat_framing']['y']
        context['energy_delta']=context['energy']-float(plan['segments'][max(0,index-1)].get('music_energy') or .5)
        if camera_kind(project,source)=='fixed':movement=_movement(s,view,context,movement,move_history)
        else:
            s['motion_enabled']=False;s['flat_framing']=dict(view['flat_framing']);movement='operator_camera'
        if plan.get('director_policy') == 'a10' or original.get('director_policy') == 'a10':
            from core.geometry_a10 import repair_auto_flat
            probe=source.get('probe') or {}
            s,s['geometry_validation']=repair_auto_flat(
                s,source_width=int(probe.get('width') or 1920),
                source_height=int(probe.get('height') or 1080))
            if s['geometry_validation']['action'] != 'none':
                movement=(s.get('motion') or {}).get('movement') or movement
        move_history.append(movement)
        if view['subject']=='general':wide_time=start
        s['performer_view_name']=view['subject'];s['editorial_subject']=view['subject']
        s['automatic_direction']={'version':VERSION,'evidence':view['evidence'],'visual':target['visual'],
                                  'music':context,'movement':movement,'source_identity':path}
        if view.get('requested_zoom'):
            s['automatic_direction']['quality_limited_zoom']={
                'requested':view['requested_zoom'],'used':view['flat_framing']['zoom']}
        s['manual_view']=False
        output['segments'][index]=s;changed.append(index);history.append(path);view_history.append((path,framing_key(view)))
        progress(round(100*len(changed)/max(1,len(plan['segments'])-boundary)),f'Choosing expressive camera views {len(changed)}/{len(plan["segments"])-boundary}')
    assert output['segments'][:boundary]==plan['segments'][:boundary]
    assert [(s['master_start_sec'],s['duration_sec']) for s in output['segments']]==[(s['master_start_sec'],s['duration_sec']) for s in plan['segments']]
    validate_plan_camera_source_consistency(output,sources=registered_video_sources(project))
    output['automatic_director']={'version':VERSION,'protected_through_shot':boundary,'changed_shots':changed}
    for key in ('camera_usage','camera_distribution','spherical_shot_usage'):output.pop(key,None)
    return output


class FrameBank:
    """Small, signature-keyed proxy frames, decoded once per song and source."""
    def __init__(self,project,plan,progress=lambda *_:None,*,start_index=0):
        self.project=project;self.progress=progress;self.profiles={};self.color_profiles=None
        self.light_segments=[{k:v for k,v in s.items() if k!='director_quality'} for s in plan['segments']]
        try:
            import cv2
            cv2.setNumThreads(1)
        except ImportError:pass
        selected=plan['segments'][start_index:] or plan['segments']
        self.start=min(float(s['master_start_sec']) for s in selected)
        self.end=max(float(s['master_start_sec'])+float(s['duration_sec']) for s in selected)

    def __call__(self,source,start,end):
        from server.camera_sync import _run_media
        from core.ffmpeg import tool_status
        from core.stages.base import file_signature
        from core.shot_quality import _quality_media_path
        path=str(_quality_media_path(source));offset=float(source.get('offset_sec') or 0)
        if path not in self.profiles:
            a=max(0.,self.start-offset);duration=min(10800.,self.end-offset-a)
            if duration<=0:return np.zeros((0,180,320,3),dtype=np.uint8)
            from core.video_light import resolved_profiles,settings as light_settings
            from core.stages.export import _color_filter
            if self.color_profiles is None:self.color_profiles=resolved_profiles(self.project,self.light_segments)
            shot={**source,'clip_path':source.get('path') or path};spec=light_settings(self.project,shot)
            color={**self.color_profiles.get(shot['clip_path'],{}),'video_light':spec} if spec is not None else {}
            correction=_color_filter(color) if color else None
            signature=[VERSION,file_signature(path),round(a,3),round(duration,3),'rgb320x180-0.5fps',correction]
            key=hashlib.sha256(json.dumps(signature,sort_keys=True).encode()).hexdigest()[:24]
            target=self.project.cache_dir/'director-frames'/(key+'.npy')
            try:pictures=np.load(target,allow_pickle=False)
            except (OSError,ValueError):
                self.progress(0,'Reading visual activity: '+Path(path).name)
                result=_run_media([str(tool_status()['ffmpeg_path']),'-v','error','-nostdin','-threads','1','-filter_threads','1',
                    '-skip_frame','nokey','-ss',str(a),'-i',path,'-t',str(duration),'-an','-vf',','.join(filter(None,[correction,'fps=0.5,scale=320:180'])),
                    '-pix_fmt','rgb24','-f','rawvideo','-'],timeout=180)
                pictures=np.frombuffer(result.stdout,dtype=np.uint8).reshape(-1,180,320,3)
                target.parent.mkdir(parents=True,exist_ok=True);temporary=target.with_suffix('.tmp')
                with temporary.open('wb') as file:np.save(file,pictures,allow_pickle=False)
                temporary.replace(target)
            self.profiles[path]=(a,pictures)
        a,pictures=self.profiles[path]
        midpoint=(start+end)/2-offset
        indices=[min(len(pictures)-1,max(0,round((t-a)/2))) for t in [midpoint-2,midpoint,midpoint+2]]
        return pictures[indices] if len(pictures) else pictures


def candidate_for_project(project,progress=lambda *_:None):
    from server.document_cache import read
    from core.stages.cut import load_coverage
    plan=read(project.artifacts_dir/'edit_plan.json')
    coverage=load_coverage(project)
    from core.shot_quality import analyze_handheld_director_quality
    def quality_progress(fraction,detail):progress(round(fraction*10),'Checking camera quality: '+detail)
    coverage={**coverage,'sources':analyze_handheld_director_quality(project,coverage.get('sources') or [],quality_progress)}
    beats_path=project.artifacts_dir/'beats.json'
    beats=json.loads(beats_path.read_text()) if beats_path.is_file() else {}
    boundary=human_boundary(project,plan)
    if not plan.get('segments') or boundary>=len(plan['segments']):return plan
    return refine(project,plan,coverage,beats,FrameBank(project,plan,progress,start_index=boundary),progress=progress)

"""Conservative musical loop selection for Push."""

import math
import subprocess
SEAM = .025
from statistics import median


def select_loop_window(start, duration, analysis):
    """Find complete four-beat groups inside the selected audio window."""
    start = float(start)
    duration = float(duration)
    end = start + duration

    if not analysis.get("tempo") or duration <= 0:
        return None

    beats = sorted(set(
        float(b) for b in analysis.get("beats_sec", [])
        if math.isfinite(float(b)) and start <= float(b) <= end
    ))

    if len(beats) < 9:
        return None

    period = median(
        b - a for a, b in zip(beats, beats[1:])
    )

    if period <= 0:
        return None

    tolerance = min(4.0, duration * 0.10)
    minimum = duration - tolerance
    candidates = []

    for i, left in enumerate(beats):
        if left - start > tolerance:
            break

        for j in range(i + 8, len(beats), 4):
            right = beats[j]
            length = right - left

            if length < minimum:
                continue

            expected = (j - i) * period
            rhythm_error = abs(length - expected) / expected

            if rhythm_error > 0.05:
                continue

            score = (
                abs(duration - length) / duration
                + 0.5 * (left - start) / duration
                + rhythm_error
            )

            candidates.append((score, left, length, j - i))

    if not candidates:
        return None

    _, left, length, count = min(candidates)

    return {
        "start_sec": round(left, 6),
        "duration_sec": round(length, 6),
        "end_sec": round(left + length, 6),
        "beat_count": count,
        "method": "rhythmic_loop_v1",
    }


def render_circular_audio(path, destination, ffmpeg, start, duration):
    """Sample-exact circular crossfade, independent of FFmpeg filter version."""
    import numpy as np
    import tempfile
    import soundfile as sf
    from pathlib import Path

    rate=48000
    total=round(float(duration)*rate)
    fade=round(SEAM*rate)
    if total <= fade:
        raise ValueError("Loop too short for crossfade")
    # Decode with 100 ms read-ahead for packetized AAC timestamp rounding.
    # Only the exact sample interval below is retained.
    with tempfile.TemporaryDirectory(prefix="push-loop-",dir=Path(destination).parent) as td:
        source=Path(td)/"source.wav"
        subprocess.run([ffmpeg,"-v","error","-nostdin","-y","-ss",str(start),
                        "-i",str(path),"-map","0:a:0","-t",f"{(total+fade)/rate+.10:.9f}",
                        "-ar",str(rate),"-c:a","pcm_s16le",str(source)],
                       check=True,capture_output=True,timeout=120)
        pcm,sr=sf.read(source,dtype="int16",always_2d=True)
        if sr!=rate or len(pcm)<total+fade:
            raise ValueError("Audio master cannot cover the selected loop seam")
        # Start after the head; blend the end into that same head.
        mix=np.linspace(0.,1.,fade,dtype=np.float64)[:,None]
        seam=np.rint(pcm[total:total+fade]*(1.-mix)+pcm[:fade]*mix)
        result=np.concatenate((pcm[fade:total],np.clip(seam,-32768,32767).astype(np.int16)))
        assert len(result)==total
        # AAC/MP4 may round its last packet independently of the video grid.
        # A two-millisecond tapered edge prevents a codec-induced click
        # without introducing the perceptible normal reel fade.
        edge=round(rate*.002)
        taper=(.5-.5*np.cos(np.linspace(0.,np.pi,edge)))[:,None]
        result[:edge]=np.rint(result[:edge]*taper).astype(np.int16)
        result[-edge:]=np.rint(result[-edge:]*taper[::-1]).astype(np.int16)
        sf.write(destination,result,rate,subtype="PCM_16",format="WAV")


def musical_candidate(y, sr, start, duration, local_beats):
    """Score the real musical context at both ends of complete four-beat groups."""
    import numpy as np
    import librosa
    beats = np.asarray(local_beats, dtype=float)
    if len(beats)<9 or len(y)<sr*2:
        return None
    period=float(np.median(np.diff(beats)))
    if not .22 <= period <= 1.5:
        return None
    hop=256
    # A loop needs a complete onset grid; the normal shot grid removes
    # leading/trailing beats, which unnecessarily discards viable joins.
    onset=librosa.onset.onset_strength(y=y,sr=sr,hop_length=hop)
    detected_tempo, frames=librosa.beat.beat_track(onset_envelope=onset,sr=sr,hop_length=hop,trim=False)
    beats=librosa.frames_to_time(frames,sr=sr,hop_length=hop)
    if len(beats)<9:return None
    period=float(np.median(np.diff(beats)))
    chroma=librosa.feature.chroma_stft(y=y,sr=sr,hop_length=hop)
    rms=librosa.feature.rms(y=y,hop_length=hop)[0]
    onset=librosa.onset.onset_strength(y=y,sr=sr,hop_length=hop)
    n=min(chroma.shape[1],len(rms),len(onset))
    width=max(3,round(period*.60*sr/hop))
    ref=float(np.percentile(rms,70))
    if ref<.0001 or np.percentile(onset,95)<.05:
        return None
    def cosine(a,b):
        norm=float(np.linalg.norm(a)*np.linalg.norm(b))
        return float(np.clip(np.dot(a,b)/norm,0,1)) if norm>1e-9 else 0.
    features=[]
    for beat in beats:
        i=round(beat*sr/hop)
        if i<width or i+width>=n:
            features.append(None);continue
        features.append((chroma[:,i-width:i].mean(axis=1),
                         chroma[:,i:i+width].mean(axis=1),
                         float(np.mean(rms[i-width:i+width])),
                         float(np.mean(onset[i-width:i+width]))))
    tolerance=min(5.,max(2.5,.15*duration))
    low=max(.5,duration-tolerance)
    high=min(60.,duration+tolerance)
    best=None
    for i,fa in enumerate(features):
        if fa is None or fa[2]<ref*.18:continue
        for j in range(i+8,len(beats),4):
            length=float(beats[j]-beats[i])
            if length>high:break
            if length<low or beats[j]+SEAM+.07>len(y)/sr:continue
            fb=features[j]
            if fb is None or fb[2]<ref*.18:continue
            expected=(j-i)*period
            rhythm_error=abs(length-expected)/expected
            if rhythm_error>.12:continue
            harmonic=(cosine(fa[0],fb[0])+cosine(fa[1],fb[1]))*.5
            energy=min(fa[2],fb[2])/max(fa[2],fb[2],1e-9)
            pulse=(min(fa[3],fb[3])+.15)/(max(fa[3],fb[3])+.15)
            similarity=.70*harmonic+.20*energy+.10*pulse
            score=similarity-.25*abs(length-duration)/max(duration,1)-.015*beats[i]/max(len(y)/sr,1)-rhythm_error*.25
            if similarity>=.72 and (best is None or score>best[0]):
                best=(score,i,j,similarity)
    if best is None:return None
    _,i,j,similarity=best
    left=float(start+beats[i]);right=float(start+beats[j])
    return {"start_sec":round(left,6),"duration_sec":round(right-left,6),
            "end_sec":round(right,6),"beat_count":int(j-i),
            "similarity":round(similarity,3),"method":"musical_context_v2"}

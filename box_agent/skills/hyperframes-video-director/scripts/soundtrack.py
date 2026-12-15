"""Deterministic stereo cues and optional local files on the same clock as the scene."""
import math
from pathlib import Path
import subprocess as sp
import wave

import numpy as np

from scene_spec import SOUNDS

RATE = 48000
def synth(cue, rng):
    kind = cue['sound']
    duration = float(cue.get('duration',dict(bell=2.6,tick=.13,hit=.75,sweep=.8,pad=3.)[kind]))
    if not .01 <= duration <= 120:
        raise ValueError('Each cue must last 0.01 to 120 seconds')
    hz = float(cue.get('hz',440))
    if not 15 <= hz <= 4000:
        raise ValueError('Cue frequency out of range')
    t = np.arange(round(RATE*duration))/RATE
    x = t/duration
    a = 2*np.pi*hz*t
    if kind=='bell':
        s=sum(v*np.sin(a*k)*np.exp(-d*x) for k,v,d in [(1,.65,4),(2.003,.25,6),(2.991,.12,9),(4.17,.05,13)])
    elif kind=='tick':
        s=(.6*np.sin(a)+.4*rng.normal(size=len(t)))*np.exp(-23*x)
    elif kind=='hit':
        s=np.sin(a+10*(1-np.exp(-45*t)))*np.exp(-6*x)
    elif kind=='pad':
        s=sum(np.sin(a*k) for k in [.997,1,1.002,1.5,2.001])*.2*np.sin(np.pi*x)**.7
    else:
        s=np.convolve(rng.normal(size=len(t)),np.ones(17)/5,'same')*np.sin(np.pi*x)**3
    s*=np.minimum(1,t/(.0006 if kind=='tick' else .006))*np.minimum(1,(duration-t)/.024)
    pan=float(cue.get('pan',0))
    if not -1<=pan<=1:
        raise ValueError('pan must be in [-1,1]')
    return s[:,None]*np.sqrt([[1-pan,1+pan]])

def assemble(film,project,temp,ffmpeg,generated=None,music=None,media=None):
    cues=[e for e in film['events'] if e.get('sound')]
    tracks=cues+film['audio']
    if generated:
        tracks.append({'generated':'engine.wav','db':film.get('engineDb',-3)})
    if music:
        tracks.append(music)
    if not tracks:
        return None
    rng=np.random.default_rng(film['seed'])
    mix=np.zeros((round(film['duration']*RATE),2),np.float32)
    for track in tracks:
        start=float(track.get('time',0))
        if not 0<=start<film['duration']:
            raise ValueError('Audio start outside timeline')
        lo=round(start*RATE)
        gain=float(track.get('db',-14 if 'sound' in track else -6))
        if not -100<=gain<=12:
            raise ValueError('dB gain out of range')
        if 'sound' in track:
            src=synth(track,rng)
        elif 'generated' in track:
            if not generated or track['generated'] not in ('engine.wav','score.wav'):
                raise ValueError('Unknown generated track')
            with wave.open(str(generated/track['generated']),'rb') as f:
                if (f.getnchannels(),f.getsampwidth(),f.getframerate())!=(2,2,RATE):
                    raise ValueError('Expected stereo PCM 48 kHz')
                src=np.frombuffer(f.readframes(f.getnframes()),'<i2').reshape(-1,2)/32768
        else:
            # 3D files are named relative to media/, standalone drawings use project paths.
            base=(media or project/'media').resolve()
            path=(base/track['file']).resolve()
            if not path.is_relative_to(base) or not path.is_file() or not base.is_relative_to(project):
                raise ValueError(f'Audio file missing or outside {base.name}/: {track["file"]}')
            skip=float(track.get('offset',0))
            length=min(float(track.get('duration',film['duration'])),film['duration']-start)
            if not (math.isfinite(skip) and skip>=0 and length>0):
                raise ValueError('Check audio offset or length')
            raw=sp.check_output([ffmpeg,'-v','error','-nostdin','-protocol_whitelist','file,pipe',
                '-ss',str(skip),'-i',str(path),'-map','0:a:0','-t',str(length),'-f','f32le',
                '-ar',str(RATE),'-ac','2','pipe:1'])
            src=np.frombuffer(raw,'<f4').reshape(-1,2).copy()
            if len(src)==0 or (track.get('duration') is not None and len(src)+.05*RATE<length*RATE):
                raise ValueError(f'Audio missing or too short: {path.name}')
            fade=min(len(src)//2,round(RATE*float(track.get('fade',.06))))
            if fade>0:
                ramp=np.linspace(0,1,fade)[:,None]
                src[:fade]*=ramp
                src[-fade:]*=ramp[::-1]
        count=min(len(src),len(mix)-lo)
        mix[lo:lo+count]+=src[:count]*10**(gain/20)
    mix[-min(len(mix),2400):]*=np.linspace(1,0,min(len(mix),2400))[:,None]
    peak=float(np.max(np.abs(mix)))
    if not math.isfinite(peak) or peak<.00001:
        raise ValueError("Audio mix is silent or contains invalid values")
    mix*=min(1,.88/peak)
    target=temp/('with-music.wav' if music else 'mix.wav')
    with wave.open(str(target),'wb') as f:
        f.setparams((2,2,RATE,0,'NONE','NONE'))
        f.writeframes((mix*32767).astype('<i2').tobytes())
    return target

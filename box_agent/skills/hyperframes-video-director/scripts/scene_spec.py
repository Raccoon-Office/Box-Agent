"""Read the same frame dimensions and clock for drawing and export checks."""
import json
import math

SOUNDS = ('bell', 'tick', 'hit', 'sweep', 'pad')
EVENT_KEYS = {'id', 'time', 'sound', 'hz', 'db', 'pan', 'duration', 'review'}
AUDIO_KEYS = {'file', 'time', 'offset', 'duration', 'db', 'fade'}


def timed_items(config, key, fields, length):
    items = config.get(key, [])
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise ValueError(f'{key} 应为对象数组')
    for i, item in enumerate(items, 1):
        # A misspelled start time would otherwise play silently at zero.
        unknown = sorted(item.keys() - fields)
        if unknown:
            raise ValueError(f'{key} 第 {i} 项不支持 {"、".join(unknown)}，可用 {"、".join(sorted(fields))}')
        for name in fields - {'id', 'sound', 'file', 'review'}:
            if name in item and (type(item[name]) not in (int, float) or not math.isfinite(item[name])):
                raise ValueError(f'{key} 第 {i} 项的 {name} 应为数字')
        if not 0 <= item.get('time', 0) < length:
            raise ValueError(f'{key} 第 {i} 项的 time 应在片长 {length:g} 秒以内')
    return items


def scene_sound(config, length):
    """Validate the events shared by drawing and sound, plus optional audio files."""
    events = timed_items(config, 'events', EVENT_KEYS, length)
    names = [event['id'] for event in events if 'id' in event]
    if any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
        raise ValueError('events 的 id 应为不重复的文字')
    for event in events:
        if 'time' not in event or ('id' not in event and 'sound' not in event):
            raise ValueError('events 每项需要 time，以及 id 或 sound')
        if 'sound' in event and event['sound'] not in SOUNDS:
            raise ValueError(f'sound 可用 {"、".join(SOUNDS)}')
    audio = timed_items(config, 'audio', AUDIO_KEYS, length)
    if any(not isinstance(track.get('file'), str) or not track['file'] for track in audio):
        raise ValueError('audio 每项需要 file')
    return events, audio



def scene_settings(path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict):
        raise ValueError('需要独立镜头 JSON')
    settings = {'width': 1920, 'height': 1080, 'fps': 30, 'duration': 4, 'options': {}}
    for key in settings:
        if key in config:
            settings[key] = config[key]
    if any(type(v) != int or not 2 <= v <= 8192 or v % 2 for v in (settings['width'], settings['height'])):
        raise ValueError('宽高须为 2 至 8192 的偶数')
    fps, duration = settings['fps'], settings['duration']
    if type(fps) != int or not 1 <= fps <= 120 or type(duration) not in (int, float) or not math.isfinite(duration):
        raise ValueError('fps 应为 1 至 120 的整数，duration 以秒为单位')
    settings['frames'] = round(duration * fps)
    if settings['frames'] < 1:
        raise ValueError('镜头不足一帧')
    settings['events'], settings['audio'] = scene_sound(config, settings['frames'] / fps)
    return config, settings

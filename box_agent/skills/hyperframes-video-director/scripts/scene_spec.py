"""Read the same frame dimensions and clock for drawing and export checks."""
import json
import math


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
    return config, settings

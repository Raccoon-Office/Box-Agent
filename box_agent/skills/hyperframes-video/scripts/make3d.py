"""Send a motion plan to the video director shipped with this plugin."""
from pathlib import Path
import sys


def main():
    root = Path(__file__).resolve().parents[1]
    # Older plugin archives nest the director. The desktop installs siblings.
    for base in (root, root.parent):
        scripts = base / 'hyperframes-video-director' / 'scripts'
        if (scripts / 'three.py').is_file():
            sys.path.insert(0, str(scripts))
            from three import main as direct
            return direct(['make', *sys.argv[1:]])
    raise SystemExit('找不到内置三维导演，请检查视频插件的安装。')


if __name__ == '__main__':
    main()

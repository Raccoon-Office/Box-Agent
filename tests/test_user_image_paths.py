"""User image references retain their boundaries without rescanning long tokens."""

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from box_agent.tools.engine.convergence import (
    _USER_IMAGE_TOKEN_RE,
    extract_user_referenced_image_paths,
)


@pytest.mark.parametrize("text,expected", [
    ('Compare "图像.PNG" and ./assets/ref.webp，then other.txt',
     ["图像.PNG", "./assets/ref.webp"]),
    (r"prefixC:\images\ref.png and D:/other/photo.jpeg",
     [r"C:\images\ref.png", "D:/other/photo.jpeg"]),
    ("a.png_suffix next.jpg2 final.svg", ["final.svg"]),
    ("foo.png/bar.jpgsuffix", ["foo.png"]),
    ("folder/a.png,other.gif", ["folder/a.png,other.gif"]),
    (".png ..png a.tiff中文", ["..png", "a.tiff"]),
])
def test_image_reference_tokens_preserve_path_and_extension_boundaries(text, expected):
    assert [match.group("path") for match in _USER_IMAGE_TOKEN_RE.finditer(text)] == expected


def test_image_paths_only_come_from_genuine_user_content(tmp_path):
    messages = [
        SimpleNamespace(role="assistant", source="user", content="assistant.png"),
        SimpleNamespace(role="user", source="framework", content="framework.png"),
        SimpleNamespace(role="user", source="user", content=[
            {"type": "text", "text": "Compare ./ref.png and ./ref.png"},
            {"type": "image_url", "image_url": {"url": str(tmp_path / "attached.jpg")}},
        ]),
    ]
    assert extract_user_referenced_image_paths(messages, str(tmp_path)) == {
        str(tmp_path / "ref.png"), str(tmp_path / "attached.jpg"),
    }


def test_long_non_image_tokens_finish_without_blocking_the_caller():
    # Bound a real scan in its own process: a regression must not hang pytest.
    # 200k characters gives the linear scan ample headroom over import/startup.
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", """
from types import SimpleNamespace
from box_agent.tools.engine.convergence import extract_user_referenced_image_paths
for character in ('大', 'a', '!'):
    message = SimpleNamespace(role='user', source='user', content=character * 200000 + '.txt')
    assert extract_user_referenced_image_paths([message]) == set()
print('completed')
"""],
        cwd=root,
        env=os.environ | {"PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "completed"

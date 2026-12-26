"""image_cutout.py keeps its OpenCV-free modes when cv2 is not installed."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from PIL import Image

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("presentation-suite")

SCRIPTS = (Path(__file__).resolve().parents[1] / "box_agent" / "skills" / "presentation-suite"
           / "skills" / "sn-ppt-standard" / "scripts")


@pytest.fixture
def cutout_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "cv2", None)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("image_cutout_without_cv2", SCRIPTS / "image_cutout.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def deck(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    image = Image.new("RGB", (120, 90), "white")
    image.paste((200, 40, 40), (35, 25, 85, 65))
    image.save(assets / "logo.png")
    return tmp_path


def test_inspect_and_flat_cutout_run_without_opencv(cutout_module, deck):
    info = cutout_module.inspect(deck, "assets/logo.png")
    assert info["flat_edge_background"] is True

    report = cutout_module.cutout(deck, "assets/logo.png", "assets/logo-cutout.png", "auto", None)
    assert report["operation"] == "flat"
    with Image.open(deck / "assets" / "logo-cutout.png") as result:
        assert result.mode == "RGBA"
        assert result.getpixel((1, 1))[3] == 0
        assert result.getpixel((60, 45))[3] == 255


def test_grabcut_without_opencv_reports_the_missing_package(cutout_module, deck, monkeypatch, capsys):
    with pytest.raises(RuntimeError, match="opencv-python-headless"):
        cutout_module.cutout(deck, "assets/logo.png", "assets/logo-cutout.png", "grabcut", None)
    assert not (deck / "assets" / "logo-cutout.png").exists()

    monkeypatch.setattr(sys, "argv", ["image_cutout.py", "cutout", str(deck),
                                      "--asset", "assets/logo.png", "--mode", "grabcut"])
    assert cutout_module.main() == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "FAIL"
    assert "GrabCut needs OpenCV" in report["error"]

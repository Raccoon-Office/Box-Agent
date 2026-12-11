import base64
import hashlib
import io
import json
from pathlib import Path
import re
import shutil

import pytest

from box_agent.assets import project_fonts


def _project_font(project: Path, name: str = "NotoSansSC.ttf", directory: str = "fonts") -> Path:
    folder = project / directory
    folder.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copyfile(project_fonts.bundled_font_dir() / name, folder / "selected.ttf"))


def _config(project: Path, **fields):
    folder = project / "materials"
    folder.mkdir(exist_ok=True)
    (folder / "font-config.json").write_text(json.dumps(fields), encoding="utf-8")


def test_project_font_directory_is_read_only_and_scoped_to_the_current_project(tmp_path, monkeypatch):
    project = tmp_path / "工作区 A"
    other = tmp_path / "工作区 B"
    first_font = _project_font(project, directory="图表字体")
    second_font = _project_font(other, name="NotoSerifSC.ttf")
    _config(project, font_dir="图表字体")
    monkeypatch.setenv("BOX_AGENT_WORKSPACE_DIR", str(project))
    monkeypatch.chdir(other)
    original_bytes = first_font.read_bytes()
    original_mtime = first_font.stat().st_mtime_ns

    assert project_fonts.font_path() == first_font.resolve()
    assert project_fonts.font_path(other) == second_font.resolve()
    assert first_font.read_bytes() == original_bytes
    assert first_font.stat().st_mtime_ns == original_mtime
    assert not (project / "assets").exists()


def test_default_is_packaged_font_and_no_workspace_font_directory_is_created(tmp_path):
    chosen = project_fonts.font_path(tmp_path)
    assert chosen == project_fonts.bundled_font_dir() / "NotoSansSC.ttf"
    assert not (tmp_path / "fonts").exists()


def test_directory_outside_project_is_rejected(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _config(project, font_dir="../unrelated")

    with pytest.raises(ValueError, match="inside the project"):
        project_fonts.font_path(project)


def test_portable_css_uses_authorized_font_files_only(tmp_path):
    selected = _project_font(tmp_path)
    assert project_fonts.font_path(tmp_path, portable=True) != selected.resolve()
    record = {
        "id": "project",
        "source_path": "fonts/selected.ttf",
        "sha256": hashlib.sha256(selected.read_bytes()).hexdigest(),
    }
    _config(tmp_path, license_acknowledged=True, fonts=[record])
    assert project_fonts.font_path(tmp_path, portable=True) == selected.resolve()
    record["sha256"] = "another font"
    _config(tmp_path, license_acknowledged=True, fonts=[record])
    assert project_fonts.font_path(tmp_path, portable=True) != selected.resolve()


def test_web_font_subset_contains_the_chart_glyphs(tmp_path):
    ttlib = pytest.importorskip("fontTools.ttLib")
    chosen = _project_font(tmp_path)
    css = project_fonts.web_css(chosen, text="销量轴季度")
    data = re.search(r"data:font/woff;base64,([A-Za-z0-9+/=]+)", css)
    assert data is not None
    with ttlib.TTFont(io.BytesIO(base64.b64decode(data[1]))) as font:
        assert font["name"].getBestFamilyName().startswith("Project Font body ")
        assert set(map(ord, "销量轴季度")).issubset(font.getBestCmap())
        assert font.getBestCmap().get(ord("龟")) is None
    assert "https://" not in css


def test_matplotlib_uses_the_project_file_for_all_chart_text(tmp_path, monkeypatch):
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "mpl"))
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    from matplotlib.text import Text

    chosen = _project_font(tmp_path)
    fig, ax = plt.subplots()
    try:
        ax.plot(["一月", "二月"], [-1, 2], label="实际")
        ax.set_title("项目销量")
        ax.set_ylabel("同比增长")
        ax.annotate("峰值", ("二月", 2))
        ax.legend()
        assert project_fonts.apply_matplotlib_font(fig, tmp_path) == chosen.resolve()
        fig.savefig(tmp_path / "chart.png")
        for label in fig.findobj(match=Text):
            if label.get_text():
                assert Path(label.get_fontproperties().get_file()) == chosen.resolve()
    finally:
        plt.close(fig)

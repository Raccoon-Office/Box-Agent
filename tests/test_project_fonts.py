import base64
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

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


def test_runtime_faces_are_found_without_reading_the_catalog(tmp_path, monkeypatch):
    def unexpected(*args):
        pytest.fail("local fonts should not need a catalog or network")

    monkeypatch.setattr(project_fonts, "_catalog_face", unexpected)
    fonts = project_fonts.bundled_font_dir()
    for family, weight, path in (
        ("Noto Sans CJK SC", 700, "NotoSansCJKsc-Bold.otf"),
        ("Arsenal SC", 400, "ArsenalSC-Regular.ttf"),
        ("IBM Plex Mono", 400, "IBMPlexMono-Regular.ttf"),
        ("Noto Serif SC", 400, "NotoSerifSC.ttf"),
    ):
        assert project_fonts.font_path(tmp_path, family=family, weight=weight, exact=True) == fonts / path
    selected = _project_font(tmp_path)
    assert project_fonts.font_path(tmp_path, family="Noto Sans SC") == selected


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    fonts = project_fonts.bundled_font_dir()
    shutil.copy(fonts / "NotoSansSC.ttf", runtime)
    data = (fonts / "ArsenalSC-Regular.ttf").read_bytes()
    url = "https://cdn.example.org/fonts/ArsenalSC.ttf"
    catalog = {"fonts": {"Arsenal SC": [
        {"weight": 700, "url": "https://cdn.example.org/bold.ttf"},
        {"weight": 400, "url": url, "sha256": hashlib.sha256(data).hexdigest()},
    ]}}
    (runtime / "catalog.json").write_text(json.dumps(catalog))
    monkeypatch.setattr(project_fonts, "bundled_font_dir", lambda: runtime)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "home"))
    return runtime, url, data


def _response(data):
    response = io.BytesIO(data)
    response.headers = {"Content-Length": str(len(data))}
    return response


@pytest.mark.parametrize("slim", [False, True])
def test_offline_font_pack_resolves_alias_and_keeps_fallback_local(tmp_path, catalog, monkeypatch, slim):
    runtime, _, data = catalog
    assets = tmp_path / "assets"
    assets.mkdir()
    if slim:
        (assets / "fonts").symlink_to(runtime, target_is_directory=True)
    else:
        shutil.copytree(runtime, assets / "fonts")
    monkeypatch.setattr(project_fonts, "bundled_font_dir", lambda: assets / "fonts")
    monkeypatch.setattr(project_fonts, "urlopen", lambda *a, **kw: pytest.fail("unexpected download"))
    metadata = assets / "fonts/catalog.json"
    fonts = json.loads(metadata.read_text())
    fonts["fonts"]["Arsenal SC"][1].update(aliases=["本地字体"], license="OFL-1.1")
    metadata.write_text(json.dumps(fonts))
    pack = tmp_path / "pack"
    pack.mkdir()
    (assets / "offline").mkdir()
    (assets / "offline/fonts").symlink_to(pack, target_is_directory=True)
    assert project_fonts.font_path(tmp_path, family="本地字体", exact=True) is None
    assert project_fonts.font_path(tmp_path, family="本地字体").name == "NotoSansSC.ttf"
    path = pack / "ArsenalSC.ttf"
    path.write_bytes(data)
    (pack / "LICENSE").write_text("Offline copyright")
    assert project_fonts.catalog_font_path("本地字体", portable=True) == path.resolve()
    selected = project_fonts.font_path(tmp_path, family="本地字体", portable=True, exact=True)
    assert selected == path.resolve()
    assert "Offline copyright" in project_fonts.web_css(selected, text="Demo")
    assert not (tmp_path / "home").exists()


def test_catalog_downloads_only_requested_face_and_reuses_cache(tmp_path, catalog, monkeypatch):
    runtime, url, data = catalog
    calls = []

    def fetch(address, *, timeout):
        calls.append(address)
        assert 0 < timeout <= 10
        return _response(data)

    monkeypatch.setattr(project_fonts, "urlopen", fetch)
    assert project_fonts.font_path(tmp_path, family="Absent", exact=True) is None
    assert project_fonts.font_path(tmp_path, family="Arsenal SC", portable=True) == runtime / "NotoSansSC.ttf"
    assert not calls
    path = project_fonts.font_path(tmp_path, family="arsenal sc")
    assert path.is_relative_to(tmp_path / "home/cache/fonts")
    assert path.read_bytes() == data
    assert project_fonts.font_path(tmp_path / "other", family="Arsenal SC") == path
    assert calls == [url]
    assert sorted(p.name for p in runtime.iterdir()) == ["NotoSansSC.ttf", "catalog.json"]
    assert not (tmp_path / "fonts").exists()


def test_toc_catalog_downloads_the_requested_weight_without_a_bundled_copy(tmp_path, monkeypatch):
    fonts = project_fonts.bundled_font_dir()
    data = (fonts / "BarlowCondensed-SemiBold.ttf").read_bytes()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    shutil.copyfile(fonts / "catalog.json", runtime / "catalog.json")
    monkeypatch.setattr(project_fonts, "bundled_font_dir", lambda: runtime)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "home"))
    calls = []

    def fetch(address, *, timeout):
        calls.append(address)
        return _response(data)

    monkeypatch.setattr(project_fonts, "urlopen", fetch)
    path = project_fonts.font_path(tmp_path, family="Barlow Condensed", weight=600, portable=True, exact=True)
    assert path and path.is_relative_to(tmp_path / "home/cache/fonts")
    assert path.read_bytes() == data
    assert project_fonts.font_path(tmp_path, family="Barlow Condensed", weight=600, exact=True) == path
    assert len(calls) == 1
    assert calls[0].endswith("/BarlowCondensed-SemiBold.ttf")


def test_catalog_alias_tries_project_and_runtime_before_downloading(tmp_path, catalog, monkeypatch):
    runtime, url, data = catalog
    entry = {"url": url, "aliases": ["测试字体", "Arsenal SC"]}
    (runtime / "catalog.json").write_text(json.dumps({"fonts": {"Arsenal": entry}}))
    local = tmp_path / "fonts" / "local.ttf"
    local.parent.mkdir()
    local.write_bytes(data)
    bundled = runtime / "canvas" / "bundled.ttf"
    bundled.parent.mkdir()
    bundled.write_bytes(data)

    def offline(*args, **kwargs):
        pytest.fail("an alias of a local font must not require the network")

    monkeypatch.setattr(project_fonts, "urlopen", offline)
    assert project_fonts.font_path(tmp_path, family="测试字体", exact=True) == local
    # The project file is not authorized for redistribution. The runtime copy is.
    assert project_fonts.font_path(tmp_path, family="测试字体", exact=True, portable=True) == bundled
    assert project_fonts.font_path(tmp_path, family="Arsenal", exact=True, portable=True) == bundled


def test_licensed_cdn_subset_resolves_alias_and_keeps_notice(tmp_path, catalog, monkeypatch):
    pytest.importorskip("fontTools")
    runtime, url, data = catalog
    notice = "Test license notice"
    (runtime / "OFL-1.1.txt").write_text(notice)
    config = {"fonts": {"Arsenal": {"url": url, "aliases": ["Arsenal SC", "测试字体"],
                                    "license": "OFL-1.1", "sha256": hashlib.sha256(data).hexdigest()}}}
    (runtime / "catalog.json").write_text(json.dumps(config))
    calls = []

    def fetch(address, *, timeout):
        calls.append(address)
        return _response(data)

    monkeypatch.setattr(project_fonts, "urlopen", fetch)
    path = project_fonts.font_path(tmp_path, family="测试字体", exact=True, portable=True)
    assert path and path.read_bytes() == data
    assert project_fonts.font_path(tmp_path, family="Arsenal", exact=True) == path
    assert notice in project_fonts.web_css(path, text="Demo")
    assert calls == [url]


def test_skill_can_distinguish_a_catalog_miss_from_an_unavailable_face(tmp_path):
    script = shutil.copy(project_fonts.__file__, tmp_path)
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    (fonts / "catalog.json").write_text(json.dumps({"fonts": {"Unavailable": "file:///invalid"}}))
    for family, code in (("Missing", 1), ("Unavailable", 3)):
        result = subprocess.run([sys.executable, script, "--project", str(tmp_path / "deck"),
                                 "--family", family, "--exact"], capture_output=True, text=True)
        assert result.returncode == code and not result.stdout


@pytest.mark.parametrize("relative,notice", [
    ("ArsenalSC-Regular.ttf", "ArsenalSC-OFL.txt"),
    ("canvas-IBMPlexMono-Regular.ttf", "IBMPlexMono-OFL.txt"),
    ("InstrumentSerif-Regular.ttf", "OFL-1.1.txt"),
    ("NotoSansCJKsc-Regular.otf", "NotoSansCJKsc-LICENSE.txt"),
])
def test_portable_css_retains_the_runtime_font_notice(relative, notice):
    pytest.importorskip("fontTools")
    fonts = project_fonts.bundled_font_dir()
    css = project_fonts.web_css(fonts / relative, text="Demo")
    assert (fonts / notice).read_text(encoding="utf-8").strip() in css


@pytest.mark.parametrize("failure", [
    "offline", "wrong hash", "unknown font", "truncated", "bad tables", "wrong family", "untrusted url", "invalid catalog",
])
def test_unavailable_cdn_keeps_offline_rendering_and_no_partial_font(tmp_path, catalog, monkeypatch, failure):
    runtime, url, data = catalog
    config = runtime / "catalog.json"
    if failure == "invalid catalog":
        config.write_text("{")
    if failure == "untrusted url":
        config.write_text(config.read_text().replace("https://", "file:///"))
    if failure in {"unknown font", "truncated", "bad tables", "wrong family"}:
        config.write_text(json.dumps({"fonts": {"Arsenal SC": url}}))

    def fetch(address, *, timeout):
        assert address == url
        if failure == "offline":
            raise TimeoutError
        if failure == "truncated":
            response = _response(data[:len(data) // 2])
            response.headers["Content-Length"] = str(len(data))
            return response
        if failure == "bad tables":
            return _response(data[:24])
        if failure == "wrong family":
            return _response((runtime / "NotoSansSC.ttf").read_bytes())
        return _response(b"not a font" if failure == "unknown font" else data + b"?")

    monkeypatch.setattr(project_fonts, "urlopen", fetch)
    assert project_fonts.font_path(tmp_path, family="Arsenal SC") == runtime / "NotoSansSC.ttf"
    assert not [p for p in (tmp_path / "home").rglob("*") if p.is_file()]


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

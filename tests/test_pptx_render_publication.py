"""PPTX QA renderer outputs stay on disk without becoming image deliveries."""

from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

from box_agent.tools.engine.artifact_results import _detect_tool_artifacts, _snapshot_workspace_signatures


SCRIPTS = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/pptx/scripts"


def published_images(root):
    references = " ".join(f"[{p.relative_to(root).as_posix()}]" for p in root.rglob("*")
                          if p.suffix in {".png", ".jpg"})
    events = _detect_tool_artifacts("render", "bash", references, None, {},
                                    _snapshot_workspace_signatures(str(root)), str(root))
    return {e.filename for e in events if e.kind == "image"}


@pytest.mark.parametrize("backend,fmt", [("poppler", "png"), ("poppler", "jpeg"), ("quicklook", "png")])
@pytest.mark.parametrize("fails", [False, True])
def test_external_renderer_marks_successful_and_partial_images(tmp_path, monkeypatch, backend, fmt, fails):
    main = runpy.run_path(str(SCRIPTS / "render_pptx.py"))["main"]
    state = main.__globals__
    pptx = tmp_path / "社区方案.pptx"
    pptx.write_bytes(b"fixture")
    out = tmp_path / "renders"
    out.mkdir()
    (out / "unrelated.png").write_bytes(b"keep")
    (out / "slide-99.png").write_bytes(b"pre-existing standalone image")
    (tmp_path / "deck-overview.png").write_bytes(b"overview")
    name = f"{pptx.name}.png" if backend == "quicklook" else f"slide-01.{'png' if fmt == 'png' else 'jpg'}"
    # Exercise overwriting an existing image as well as new files.
    (out / name).write_bytes(b"old")
    binaries = iter([None, None] if backend == "quicklook" else ["soffice", "pdftoppm"])
    monkeypatch.setitem(state, "find_binary", lambda _: next(binaries))
    monkeypatch.setattr(state["platform"], "system", lambda: "Darwin")
    monkeypatch.setattr(state["shutil"], "which", lambda _: "qlmanage")
    monkeypatch.setitem(state, "render_pdf_with_node", lambda *args: False)

    def run(cmd, **kwargs):
        if cmd[0] == "soffice":
            work = Path(cmd[cmd.index("--outdir") + 1])
            (work / f"{pptx.stem}.pdf").write_bytes(b"pdf")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        (out / name).write_bytes(b"new rendered page")
        return subprocess.CompletedProcess(cmd, 1 if fails else 0, "", "failed" if fails else "")

    monkeypatch.setitem(state, "run", run)
    monkeypatch.setattr(sys, "argv", ["render_pptx.py", str(pptx), "--out", str(out), "--format", fmt])
    assert main() == (1 if fails else 0)
    assert (out / name).read_bytes() == b"new rendered page"
    assert published_images(tmp_path) == {"unrelated.png", "slide-99.png", "deck-overview.png"}


def test_rerender_identifies_only_unchanged_current_pages(tmp_path, monkeypatch, capsys):
    main = runpy.run_path(str(SCRIPTS / "render_pptx.py"))["main"]
    state = main.__globals__
    pptx = tmp_path / "pages.pptx"
    pptx.write_bytes(b"fixture")
    out = tmp_path / "renders"
    out.mkdir()
    for page in (1, 2, 3):
        (out / f"slide-{page}.png").write_bytes(b"old")
    monkeypatch.setitem(state, "find_binary", lambda _: "renderer")

    def run(cmd, **kwargs):
        if "--outdir" in cmd:
            (Path(cmd[cmd.index("--outdir") + 1]) / "pages.pdf").write_bytes(b"pdf")
        else:
            (out / "slide-1.png").write_bytes(b"old")
            (out / "slide-2.png").write_bytes(b"new")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setitem(state, "run", run)
    monkeypatch.setattr(sys, "argv", ["render_pptx.py", str(pptx), "--out", str(out)])
    assert main() == 0
    report = capsys.readouterr().out
    assert "Unchanged PPTX previews: slide-1.png." in report
    assert "slide-2.png" in report and "slide-3.png" not in report
    assert (out / "slide-3.png").read_bytes() == b"old"


def test_renderer_exception_still_marks_partial_output(tmp_path, monkeypatch):
    render = runpy.run_path(str(SCRIPTS / "render_pptx.py"))["run_image_renderer"]

    def fail(cmd):
        (tmp_path / "slide-1.png").write_bytes(b"partial")
        raise OSError("renderer failed")

    monkeypatch.setitem(render.__globals__, "run", fail)
    with pytest.raises(OSError, match="renderer failed"):
        render(["renderer"], tmp_path, "slide-*.png")
    assert published_images(tmp_path) == set()


@pytest.mark.parametrize("fails", [False, True])
def test_pdfjs_script_marks_each_page_even_if_a_later_page_fails(tmp_path, fails):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the pdf.js script check")
    script = tmp_path / "pdfjs_render.js"
    shutil.copyfile(SCRIPTS / script.name, script)
    shutil.copyfile(SCRIPTS / "artifact_delivery.js", tmp_path / "artifact_delivery.js")
    # Only the rendering dependencies are faked; run the shipped entry point unchanged.
    pdfjs = tmp_path / "node_modules/pdfjs-dist/legacy/build/pdf.mjs"
    pdfjs.parent.mkdir(parents=True)
    pdfjs.write_text("export function getDocument() { return {promise: Promise.resolve({numPages: 2, "
                    "async getPage(n) { return {getViewport() {return {width:1,height:1}}, "
                    f"render() {{ if (n === 2 && {str(fails).lower()}) throw Error('page failed'); "
                    "return {promise:Promise.resolve()}}}}})};}")
    canvas = tmp_path / "node_modules/@napi-rs/canvas/index.js"
    canvas.parent.mkdir(parents=True)
    canvas.write_text("exports.createCanvas = () => ({getContext:()=>({}), toBuffer:()=>Buffer.from('png')});")
    pdf = tmp_path / "deck.pdf"
    pdf.write_bytes(b"pdf fixture")
    out = tmp_path / "renders"
    result = subprocess.run([node, str(script), str(pdf), "--out", str(out)], capture_output=True, text=True)
    assert result.returncode == (1 if fails else 0), result.stderr
    assert len(list(out.glob("slide-*.png"))) == (1 if fails else 2)
    (out / "deck-overview.png").write_bytes(b"overview")
    assert published_images(out) == {"deck-overview.png"}


@pytest.mark.parametrize("mode", ["timeout", "no_pdf", "success"])
def test_conversion_is_isolated_bounded_and_rejects_stale_pdf(tmp_path, monkeypatch, mode, capsys):
    main = runpy.run_path(str(SCRIPTS / "render_pptx.py"))["main"]
    state = main.__globals__
    deck = tmp_path / "项目 进展.pptx"
    deck.touch()
    pdf = deck.with_suffix(".pdf")
    pdf.write_bytes(b"stale")
    binaries = iter(["soffice", "pdftoppm"])
    monkeypatch.setitem(state, "find_binary", lambda _: next(binaries))
    monkeypatch.setattr(sys, "argv", ["render_pptx.py", str(deck), "--out", str(tmp_path)])
    work = []

    def convert(cmd, **kwargs):
        if cmd[0] == "soffice":
            assert 0 < kwargs["timeout"] < 240
            directory = Path(cmd[cmd.index("--outdir") + 1])
            assert directory != tmp_path
            work.append(directory)
            assert f"-env:UserInstallation={(directory / 'profile').as_uri()}" in cmd
            if mode == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            if mode == "success":
                (directory / pdf.name).write_bytes(b"fresh")
        else:
            assert mode == "success" and pdf.read_bytes() == b"fresh"
            (tmp_path / "slide-1.png").touch()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", convert)
    assert main() == (0 if mode == "success" else 1)
    assert work and not work[0].exists()
    if mode != "success":
        assert pdf.read_bytes() == b"stale"
    if mode == "timeout":
        assert "timed out" in capsys.readouterr().err


@pytest.mark.parametrize("rendered", [[1], [1, 3], [1, 2]])
def test_overview_uses_only_current_complete_pptx_pages(tmp_path, monkeypatch, rendered):
    from pptx import Presentation

    monkeypatch.syspath_prepend(str(SCRIPTS))
    main = runpy.run_path(str(SCRIPTS / "render_pptx.py"))["main"]
    source = tmp_path / "input.pptx"
    deck = Presentation()
    for _ in range(2):
        deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source)
    before = source.read_bytes()
    output = tmp_path / "overview.png"
    (tmp_path / "slide-02.png").write_bytes(b"stale")

    def render(args):
        for page in rendered:
            (args.out / f"slide-{page:02}.png").write_bytes(b"current")
        return 0

    def sheet(cmd, **kwargs):
        assert "--publish-artifact" in cmd
        assert all(path.read_bytes() == b"current" for path in Path(cmd[2]).glob("*.png"))
        Path(cmd[cmd.index("--out") + 1]).write_bytes(b"overview")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setitem(main.__globals__, "render", render)
    monkeypatch.setitem(main.__globals__, "node_command", lambda: "node")
    monkeypatch.setitem(main.__globals__, "run", sheet)
    monkeypatch.setattr(sys, "argv", ["render_pptx.py", str(source), "--overview", str(output)])
    assert main() == (0 if rendered == [1, 2] else 1)
    assert output.exists() == (rendered == [1, 2])
    assert source.read_bytes() == before

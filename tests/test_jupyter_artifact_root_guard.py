"""Regression coverage for execute_code cwd write confinement."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from box_agent.tools.jupyter_tool import JupyterSandboxTool, SandboxEnvironment


@pytest.mark.asyncio
async def test_execute_code_blocks_parent_writes_and_allows_cwd_writes(
    tmp_path: Path,
    monkeypatch,
) -> None:
    async def skip_unrelated_package_verification(
        _self: SandboxEnvironment,
        _on_progress=None,
    ) -> None:
        return None

    monkeypatch.setattr(
        SandboxEnvironment,
        "_verify_packages",
        skip_unrelated_package_verification,
    )
    session_root = tmp_path / "session"
    session_root.mkdir()
    (session_root / "input.txt").write_text("source", encoding="utf-8")
    allowed_tmp = tmp_path / "kernel-tmp"
    allowed_tmp.mkdir()
    monkeypatch.setattr(
        "box_agent.tools.jupyter_tool.tempfile.gettempdir",
        lambda: str(allowed_tmp),
    )
    tool = JupyterSandboxTool(
        workspace_dir=str(session_root),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )
    session_id = "cwd-guard"

    try:
        blocked = await tool.execute(
            code=(
                "from pathlib import Path\n"
                "target = Path('../research/exact-page-reads.json')\n"
                "target.parent.mkdir(parents=True, exist_ok=True)\n"
                "target.write_text('{}', encoding='utf-8')"
            ),
            session_id=session_id,
        )

        assert blocked.success is False
        assert "EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE" in (blocked.error or "")
        assert not (tmp_path / "research" / "exact-page-reads.json").exists()

        allowed = await tool.execute(
            code=(
                "from pathlib import Path\n"
                "source = Path('input.txt').read_text(encoding='utf-8')\n"
                "target = Path('research/result.txt')\n"
                "target.parent.mkdir(parents=True, exist_ok=True)\n"
                "target.write_text(source, encoding='utf-8')\n"
                "print(target)"
            ),
            session_id=session_id,
        )

        assert allowed.success is True
        assert (session_root / "research" / "result.txt").read_text(
            encoding="utf-8"
        ) == "source"

        if sys.platform in {"darwin", "linux"}:
            outside = tmp_path / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep", encoding="utf-8")
            for operation in (
                "os.unlink('keep.txt', dir_fd=directory)",
                "os.mkdir('created', dir_fd=directory)",
                "os.replace('research/result.txt', 'replacement.txt', dst_dir_fd=directory)",
            ):
                denied = await tool.execute(
                    code=(
                        f"import os\ndirectory = os.open({str(outside)!r}, os.O_RDONLY)\n"
                        f"try:\n    {operation}\nfinally:\n    os.close(directory)"
                    ),
                    session_id=session_id,
                )
                assert not denied.success
                assert "EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE" in denied.error
            assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
            assert not (outside / "created").exists()
            assert not (outside / "replacement.txt").exists()
            assert (session_root / "research/result.txt").read_text(encoding="utf-8") == "source"
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
async def test_large_attachment_history_survives_unrelated_cells_and_bulk_reads(tmp_path, monkeypatch):
    from box_agent.tools.attachment_versions import AttachmentVersions
    from box_agent.tools.file_tools import WriteTool

    async def skip_packages(self, _on_progress=None):
        pass

    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", skip_packages)
    workspace = tmp_path / "session"
    workspace.mkdir()
    files = [workspace / f"项目销售报告-审核完成版-{i:03d}.txt" for i in range(400)]
    for path in files:
        path.write_text("before")
    versions = AttachmentVersions()
    versions.replace([str(path) for path in files])
    for path in files:
        versions.observe(path)
    baseline = versions.observed.copy()
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace), runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )
    writer = WriteTool(workspace_dir=str(workspace))
    tool._attachment_versions = writer._attachment_versions = versions

    async def run(code):
        result = await tool.execute(code=code, session_id="large-history")
        assert result.success, result.error

    try:
        files[0].write_text("external")
        await run("print(2 + 2)")
        assert versions.observed == baseline
        assert "ATTACHMENT_EXTERNAL_CHANGED" in versions.check_write(files[0])
        await run(f"from pathlib import Path\np = Path({str(files[0])!r})\nprint(p.read_text())")
        assert (await writer.execute(path=str(files[0]), content="after reread")).success
        # Even when the changes alone exceed the 32 KiB stdout preview, all
        # confirmed reads reach the next cell without spilling internal data.
        versions.observed.clear()
        await run("for item in p.parent.glob('*.txt'):\n    item.read_text()")
        assert len(versions.observed) == len(files)
        await run("p.write_text('saved')")
        assert str(files[0]) not in versions.observed
        assert len(versions.observed) == len(files) - 1
        assert not list((workspace / ".box-agent" / "tool-results").glob("stdout-*.txt"))
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
async def test_original_file_conflict_and_exact_file_scope(tmp_path, monkeypatch):
    from box_agent.tools.attachment_versions import AttachmentVersions

    async def skip_packages(self, _on_progress=None):
        return None

    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", skip_packages)
    workspace = tmp_path / "session"
    workspace.mkdir()
    kernel_tmp = tmp_path / "kernel-tmp"
    kernel_tmp.mkdir()
    monkeypatch.setattr("box_agent.tools.jupyter_tool.tempfile.gettempdir", lambda: str(kernel_tmp))
    original = tmp_path / "original.txt"
    original.write_text("before")
    sibling = tmp_path / "sibling.txt"
    sibling.write_text("keep")
    versions = AttachmentVersions()
    versions.replace([str(original)])
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable, "TMPDIR": str(kernel_tmp), "TEMP": str(kernel_tmp), "TMP": str(kernel_tmp)},
    )
    tool._attachment_versions = versions

    async def run(code):
        return await tool.execute(code=code, session_id="original-guard")

    try:
        required = await run(f"from pathlib import Path\np = Path({str(original)!r})\np.write_text('blind')")
        assert not required.success
        assert "ATTACHMENT_READ_REQUIRED" in required.error
        assert original.read_text() == "before"
        read = await run("print(p.read_text())")
        assert read.success, read.error
        assert str(original) in versions.observed
        original.write_text("external")
        blocked = await run("p.write_text('stale')")
        assert not blocked.success
        assert "ATTACHMENT_EXTERNAL_CHANGED" in blocked.error
        assert original.read_text() == "external"
        refreshed = await run("print(p.read_text())")
        assert refreshed.success, refreshed.error
        saved = await run("p.write_text('updated')")
        assert saved.success, saved.error
        assert original.read_text() == "updated"
        assert str(original) not in versions.observed
        denied = await run(f"Path({str(sibling)!r}).write_text('wrong')")
        assert not denied.success
        assert "EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE" in denied.error
        assert sibling.read_text() == "keep"
        versions.replace([str(sibling)])
        revoked = await run("p.write_text('revoked')")
        assert not revoked.success
        assert "EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE" in revoked.error
        assert original.read_text() == "updated"
        assert (await run(f"q = Path({str(sibling)!r}); q.write_text(q.read_text() + '!')")).success
        versions.replace([])
        removed = await run("q.write_text('revoked')")
        assert not removed.success and "EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE" in removed.error
        assert sibling.read_text() == "keep!"
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
async def test_only_content_reads_refresh_the_original_for_other_tools(tmp_path, monkeypatch):
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.file_tools import WriteTool
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    async def skip_packages(self, _on_progress=None):
        return None

    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", skip_packages)
    workspace = tmp_path / "session"
    workspace.mkdir()
    original = tmp_path / "original.txt"
    original.write_text("before")
    grants = GrantStore()
    grants.replace_attachment_files([str(original)])
    policy = CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(workspace))
    options = dict(workspace_dir=str(workspace), allow_full_access=False,
                   permission_engine=PermissionEngine(policy, workspace, grant_store=grants))
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace), runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )
    tool._attachment_versions = grants.attachment_versions
    writer = WriteTool(**options)

    async def run(code):
        result = await tool.execute(code=code, session_id="original-reads")
        assert result.success, result.error

    try:
        await run(f"from pathlib import Path\nimport io\np = Path({str(original)!r})\np.open().close()")
        blind = await writer.execute(path=str(original), content="blind")
        assert not blind.success and "ATTACHMENT_READ_REQUIRED" in blind.error
        assert (await ReadTool(**options).execute(str(original))).success
        await run("held = p.open(); first = held.read(1)")
        original.write_text("external")
        for code in (
            "held.read(); held.close()",
            "open(p).close()",
            "with io.open(p, 'rb') as f: f.read(0)",
            "with p.open() as f: f.seek(100); f.read()",
            "try: open(p, encoding='not-a-codec')\nexcept LookupError: pass",
        ):
            await run(code)
            stale = await writer.execute(path=str(original), content="stale")
            assert not stale.success and "ATTACHMENT_EXTERNAL_CHANGED" in stale.error, code
            assert original.read_text() == "external"

        await run("with open(p) as f: assert f.read() == 'external'")
        saved = await writer.execute(path=str(original), content="updated")
        assert saved.success, saved.error
        original.write_text("")
        await run("assert p.read_text() == ''; p.write_text('after empty read')")
        assert original.read_text() == "after empty read"
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["docx", "xlsx"])
async def test_office_original_save_detects_external_changes(tmp_path, monkeypatch, kind):
    from box_agent.tools.attachment_versions import AttachmentVersions

    async def skip_packages(self, _on_progress=None):
        return None

    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", skip_packages)
    workspace = tmp_path / "session"
    workspace.mkdir()
    kernel_tmp = tmp_path / "kernel-tmp"
    kernel_tmp.mkdir()
    monkeypatch.setattr("box_agent.tools.jupyter_tool.tempfile.gettempdir", lambda: str(kernel_tmp))
    original = tmp_path / f"original.{kind}"
    if kind == "docx":
        Document = pytest.importorskip("docx").Document
        def create(value):
            document = Document()
            document.add_paragraph(value)
            document.save(original)
        load = f"from docx import Document\ndoc = Document({str(original)!r})"
        change = "doc.paragraphs[0].text = 'agent'"
        def content():
            return Document(original).paragraphs[0].text
    else:
        openpyxl = pytest.importorskip("openpyxl")
        Workbook, load_workbook = openpyxl.Workbook, openpyxl.load_workbook
        def create(value):
            document = Workbook()
            document.active["A1"] = value
            document.save(original)
        load = f"from openpyxl import load_workbook\ndoc = load_workbook({str(original)!r})"
        change = "doc.active['A1'] = 'agent'"
        def content():
            return load_workbook(original).active["A1"].value
    load = f"import tempfile\ntempfile.tempdir = {str(kernel_tmp)!r}\n" + load
    create("before")
    versions = AttachmentVersions()
    versions.replace([str(original)])
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable, "TMPDIR": str(kernel_tmp), "TEMP": str(kernel_tmp), "TMP": str(kernel_tmp)},
    )
    tool._attachment_versions = versions

    async def run(code):
        return await tool.execute(code=code, session_id=f"office-{kind}")

    try:
        loaded = await run(load)
        assert loaded.success, loaded.error
        create("external")
        stale = await run(f"{change}\ndoc.save({str(original)!r})")
        assert not stale.success
        assert "ATTACHMENT_EXTERNAL_CHANGED" in stale.error
        assert content() == "external"
        saved = await run(f"{load}\n{change}\ndoc.save({str(original)!r})")
        assert saved.success, saved.error
        assert content() == "agent"
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
@pytest.mark.parametrize('opener', ['open', 'io.open', 'p.open', 'os.open', 'detach', 'dup', 'dup2'])
async def test_persistent_kernel_cannot_write_original_through_previous_cell_handle(tmp_path, monkeypatch, opener):
    from box_agent.tools.attachment_versions import AttachmentVersions

    async def skip_packages(self, _on_progress=None):
        return None

    monkeypatch.setattr(SandboxEnvironment, '_verify_packages', skip_packages)
    workspace = tmp_path / 'session'
    workspace.mkdir()
    original = workspace / 'original.txt'
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    tool = JupyterSandboxTool(workspace_dir=str(workspace), runtime_env={'BOX_AGENT_SANDBOX_PYTHON': sys.executable})
    tool._attachment_versions = versions
    async def run(code):
        return await tool.execute(code=code, session_id='persistent-writer')
    try:
        read = await run(f'import io, os\nfrom pathlib import Path\np = Path({str(original)!r})\nold = p.read_text()')
        assert read.success, read.error
        opening = {'open': "handle = open(p, 'r+')", 'io.open': "handle = io.open(p, 'r+')",
                   'p.open': "handle = p.open('r+')", 'os.open': "handle = os.open(p, os.O_RDWR)",
                   'detach': "outer = p.open('r+b'); handle = outer.detach()",
                   'dup': "outer = p.open('r+b'); handle = os.dup(outer.fileno())",
                   'dup2': "outer = p.open('r+b'); handle = os.open('independent-fd.txt', os.O_RDWR | os.O_CREAT); os.dup2(outer.fileno(), handle)"}[opener]
        opened = await run(opening)
        assert opened.success, opened.error
        original.write_text('external edit')
        writing = ("os.lseek(handle, 0, os.SEEK_SET); os.write(handle, b'stale')" if opener in {'os.open', 'dup', 'dup2'}
                   else "handle.seek(0); handle.write(b'stale'); handle.flush()" if opener == 'detach'
                   else "handle.seek(0); handle.write('stale'); handle.flush()")
        blocked = await run(writing)
        assert not blocked.success
        assert original.read_text() == 'external edit'
        continued = await run("Path('independent.txt').write_text('continued')")
        assert continued.success, continued.error
        fresh = await run("latest = p.read_text(); p.write_text(latest + ' fresh')")
        assert fresh.success, fresh.error
        assert original.read_text() == 'external edit fresh'
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
async def test_cell_error_finalizes_buffered_original_writes_before_next_cell(tmp_path, monkeypatch):
    from box_agent.tools.attachment_versions import AttachmentVersions

    async def skip_packages(self, _on_progress=None):
        return None

    monkeypatch.setattr(SandboxEnvironment, '_verify_packages', skip_packages)
    original = tmp_path / 'original.txt'
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), runtime_env={'BOX_AGENT_SANDBOX_PYTHON': sys.executable})
    tool._attachment_versions = versions
    async def run(code):
        return await tool.execute(code=code, session_id='buffered-writer')
    try:
        read = await run(f'from pathlib import Path\np = Path({str(original)!r})\nold = p.read_text()')
        assert read.success, read.error
        failed = await run("handle = p.open('w'); handle.write('pending'); raise ValueError('intentional cell failure')")
        assert not failed.success and 'intentional cell failure' in failed.error
        assert original.read_text() == 'pending'
        original.write_text('external edit')
        closed = await run("assert handle.closed; handle.close(); print('continued')")
        assert closed.success, closed.error
        assert original.read_text() == 'external edit'
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
@pytest.mark.parametrize('first_write', ["p.write_text('first save')", "fd = os.open(p, os.O_WRONLY | os.O_TRUNC); os.write(fd, b'first save'); os.close(fd)"])
async def test_persistent_kernel_rechecks_original_between_writes_in_one_cell(tmp_path, monkeypatch, first_write):
    import asyncio
    from box_agent.tools.attachment_versions import AttachmentVersions

    async def skip_packages(self, _on_progress=None):
        return None

    monkeypatch.setattr(SandboxEnvironment, '_verify_packages', skip_packages)
    original = tmp_path / 'original.txt'
    original.write_text('before')
    ready, release = tmp_path / 'ready', tmp_path / 'release'
    versions = AttachmentVersions()
    versions.replace([str(original)])
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), runtime_env={'BOX_AGENT_SANDBOX_PYTHON': sys.executable})
    tool._attachment_versions = versions

    async def run(code):
        return await tool.execute(code=code, session_id='same-cell-writes')

    pending = None
    try:
        read = await run(f'import os, time\nfrom pathlib import Path\np = Path({str(original)!r})\nold = p.read_text()')
        assert read.success, read.error
        pending = asyncio.create_task(run(first_write + f"\nPath({str(ready)!r}).write_text('ready')\ndeadline = time.monotonic() + 20\nwhile not Path({str(release)!r}).exists():\n    assert time.monotonic() < deadline, 'host synchronization timeout'\n    time.sleep(0.02)\np.write_text('stale second save')"))

        async def wait_ready():
            while not ready.exists():
                if pending.done():
                    result = await pending
                    pytest.fail(f'first save failed: {result.error}')
                await asyncio.sleep(0.02)

        await asyncio.wait_for(wait_ready(), timeout=20)
        assert original.read_text() == 'first save'
        original.write_text('external edit')
        release.write_text('go')
        blocked = await pending
        assert not blocked.success and 'ATTACHMENT_EXTERNAL_CHANGED' in blocked.error
        assert original.read_text() == 'external edit'
        continued = await run("Path('independent.txt').write_text('continued'); latest = p.read_text(); p.write_text(latest + ' fresh'); latest = p.read_text(); p.write_text(latest + ' second')")
        assert continued.success, continued.error
        assert original.read_text() == 'external edit fresh second'
    finally:
        release.touch()
        if pending is not None and not pending.done():
            await pending
        await JupyterSandboxTool.shutdown_all()


async def test_nested_file_creation_and_modification_survive_late_cell_failure(tmp_path):
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="nested-files")
    try:
        first = await tool.execute(
            "from pathlib import Path\np = Path('reports/summary.csv')\np.parent.mkdir()\n"
            "p.write_text('first')\nraise ValueError('check failed')", python_path=sys.executable,
        )
        assert not first.success and "check failed" in first.error
        assert "reports/summary.csv" in first.content
        second = await tool.execute("p.write_text('second version')\nprint('verified')")
        assert second.success and "reports/summary.csv" in second.content
        assert (tmp_path / "reports/summary.csv").read_text() == "second version"
        third = await tool.execute("print('unrelated')")
        assert third.success and third.content == "unrelated"
    finally:
        await tool.shutdown_owned_sessions()

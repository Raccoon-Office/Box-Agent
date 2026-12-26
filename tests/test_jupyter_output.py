"""Large Python output stays bounded without losing its recoverable full text."""

from __future__ import annotations

import queue
from pathlib import Path

import pytest

from box_agent.tools.output_capture import (
    OUTPUT_PREVIEW_BYTES,
    OUTPUT_REPLY_BYTES,
    OutputCapture,
    bound_output_text,
)
from box_agent.tools.jupyter_tool import InProcessKernelSession, JupyterKernelSession
from box_agent.tools.jupyter_output import compact_output


def _saved_path(reply: str) -> Path:
    return Path(reply.split("Full output saved to: ", 1)[1].splitlines()[0])


def test_small_output_remains_verbatim_without_creating_files(tmp_path):
    capture = OutputCapture(tmp_path / "outputs")
    capture.append("hello\n")
    capture.append("中文🙂\n")
    assert capture.finish() == "hello\n中文🙂\n"
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize("single_chunk", [False, True])
def test_large_output_keeps_head_tail_and_complete_utf8_file(tmp_path, single_chunk):
    chunks = ["HEAD\n", *(f"{i}:中文🙂\\x00\n" * 100 for i in range(200)), "TAIL\n"]
    text = "".join(chunks)
    capture = OutputCapture(tmp_path)
    for chunk in [text] if single_chunk else chunks:
        capture.append(chunk)
        assert len(capture._preview) <= OUTPUT_PREVIEW_BYTES
    reply = capture.finish(with_reference=True)
    assert len(reply.encode("utf-8")) < OUTPUT_REPLY_BYTES
    assert "HEAD\n" in reply and "TAIL\n" in reply
    assert "middle omitted" in reply
    assert _saved_path(reply).read_bytes() == text.encode("utf-8")
    assert len(list(tmp_path.iterdir())) == 1


def test_persisted_preview_is_not_spilled_again_by_final_text_guard(tmp_path):
    capture = OutputCapture(tmp_path)
    capture.append("x" * 100_000)
    reply = capture.finish()
    assert bound_output_text(reply, tmp_path) == reply
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize("failure", ["mkdir", "open", "write", "close"])
def test_output_persistence_failures_keep_draining_and_report_data_loss(
    tmp_path, monkeypatch, failure,
):
    directory = tmp_path / "outputs"
    path_open = Path.open
    path_mkdir = Path.mkdir

    class FailingFile:
        def __init__(self, stream):
            self.stream = stream
            self.writes = 0

        def write(self, data):
            self.writes += 1
            if failure == "write" and self.writes == 3:
                raise OSError("disk full")
            return self.stream.write(data)

        def close(self):
            self.stream.close()
            if failure == "close":
                raise OSError("flush failed")

    def open_file(path, *args, **kwargs):
        if path.parent == directory:
            if failure == "open":
                raise PermissionError("cannot create output")
            return FailingFile(path_open(path, *args, **kwargs))
        return path_open(path, *args, **kwargs)

    def mkdir(path, *args, **kwargs):
        if path == directory and failure == "mkdir":
            raise PermissionError("cannot create output directory")
        return path_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    capture = OutputCapture(directory)
    capture.append("HEAD" + "x" * 100_000)
    capture.append("TAIL")
    reply = capture.finish(with_reference=True)
    assert "Full output unavailable" in reply
    assert "Full output saved to:" not in reply
    assert "cannot be recovered" in reply
    assert "HEAD" in reply and "TAIL" in reply
    assert len(reply.encode("utf-8")) < OUTPUT_REPLY_BYTES
    assert capture._stream is None
    assert not hasattr(reply, "complete_path")


class _OutputKernelClient:
    def __init__(self, messages):
        self.messages = messages
        self.pending = iter(())

    def execute(self, code, silent=False):
        self.pending = iter([
            *self.messages,
            {"msg_type": "status", "content": {"execution_state": "idle"}},
        ])
        return "msg-1"

    def get_iopub_msg(self, timeout=None):
        try:
            return next(self.pending)
        except StopIteration:
            raise queue.Empty() from None


@pytest.mark.parametrize("session_type", [JupyterKernelSession, InProcessKernelSession])
@pytest.mark.parametrize("channel", ["stdout", "stderr", "error"])
def test_both_kernel_types_bound_large_output_and_preserve_execution_status(
    tmp_path, session_type, channel,
):
    session = (
        session_type("s", tmp_path, object())
        if session_type is JupyterKernelSession
        else session_type("s", tmp_path)
    )
    text = "HEAD\n" + "中文\\x00\n" * 100_000 + "TAIL\n"
    message = (
        {"msg_type": "error", "content": {"ename": "ValueError", "evalue": text}}
        if channel == "error"
        else {"msg_type": "stream", "content": {"name": channel, "text": text}}
    )
    session._kc = _OutputKernelClient([message])
    result = session.execute("print('large output')")
    stdout, images, error = result.output, result.images, result.error
    assert images == []
    reply = error if channel == "error" else stdout
    assert (error is not None) is (channel == "error")
    assert len(reply.encode("utf-8")) < OUTPUT_REPLY_BYTES
    expected = f"ValueError: {text}\n" if channel == "error" else text
    assert _saved_path(reply).read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("session_type", [JupyterKernelSession, InProcessKernelSession])
def test_kernel_keeps_draining_to_idle_when_output_cannot_be_saved(tmp_path, monkeypatch, session_type):
    session = (
        session_type("s", tmp_path, object())
        if session_type is JupyterKernelSession
        else session_type("s", tmp_path)
    )
    session._kc = _OutputKernelClient([
        {"msg_type": "stream", "content": {"name": "stdout", "text": "HEAD" + "x" * 100_000}},
        {"msg_type": "stream", "content": {"name": "stderr", "text": "TAIL"}},
    ])
    path_open = Path.open

    def deny_output(path, *args, **kwargs):
        if path.parent.name == "tool-results":
            raise PermissionError("cannot save output")
        return path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_output)
    result = session.execute("print('large output')")
    stdout, error = result.output, result.error
    assert error is None  # Storage failure must not become a false kernel timeout.
    assert "Full output unavailable" in stdout
    assert "HEAD" in stdout and "TAIL" in stdout


def test_capture_memory_does_not_grow_with_total_stream_size(tmp_path):
    import gc
    import tracemalloc

    capture = OutputCapture(tmp_path)
    chunk = "x" * 8192
    owned_trace = not tracemalloc.is_tracing()
    if owned_trace:
        tracemalloc.start()
    try:
        for _ in range(20):
            capture.append(chunk)
        gc.collect()
        warmed = tracemalloc.get_traced_memory()[0]
        for _ in range(5120):
            capture.append(chunk)
        gc.collect()
        assert tracemalloc.get_traced_memory()[0] - warmed < 128 * 1024
        assert capture.total_bytes > 32 * 1024 * 1024
        assert _saved_path(capture.finish()).stat().st_size == capture.total_bytes
    finally:
        capture.finish()
        if owned_trace:
            tracemalloc.stop()


async def test_real_kernel_large_print_is_recoverable_and_next_call_keeps_state(
    tmp_path, tmp_path_factory, monkeypatch,
):
    import sys
    import time

    from box_agent.tools.engine.artifact_results import _snapshot_workspace
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools import jupyter_tool
    from box_agent.tools.jupyter_tool import JupyterSandboxTool, SandboxEnvironment

    state_dir = tmp_path_factory.mktemp("output-kernel-state")
    monkeypatch.setattr(jupyter_tool, "SANDBOX_BASE_DIR", state_dir / "sandbox")
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", state_dir / "packages")
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_retired_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_sandbox_env", None)
    monkeypatch.setattr(JupyterSandboxTool, "_sandbox_env_key", None)

    async def skip_default_package_verification(self, on_progress=None):
        pass

    execute = JupyterKernelSession.execute
    started = time.monotonic()
    execution_count = 0

    def execute_with_diagnostics(self, code, timeout=60, **kwargs):
        nonlocal execution_count
        phase = "setup" if execution_count == 0 else f"execution-{execution_count}"
        execution_count += 1
        print(f"output-kernel: {phase} start at {time.monotonic() - started:.3f}s",
              file=sys.stderr, flush=True)
        if phase == "setup":
            # Keep the real setup and its 30-second deadline. A cold-font or
            # other kernel stall should leave a stack before that deadline.
            assert timeout == 30
            code = (
                "import faulthandler, sys\n"
                "faulthandler.dump_traceback_later(25, file=sys.__stderr__)\n"
                + code + "\nfaulthandler.cancel_dump_traceback_later()\n"
            )
        result = execute(self, code, timeout, **kwargs)
        print(f"output-kernel: {phase} end at {time.monotonic() - started:.3f}s; "
              f"error={result.error!r}; alive={self.is_alive()}", file=sys.stderr, flush=True)
        return result

    monkeypatch.setattr(JupyterKernelSession, "execute", execute_with_diagnostics)
    # Use the test runner's existing interpreter/ipykernel; do not install or
    # prepare a user runtime as part of this source-level integration test.
    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", skip_default_package_verification)
    tool = JupyterSandboxTool(
        workspace_dir=str(tmp_path), runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
        process_owner_id="output-regression",
    )
    assert tool._get_sandbox_env().base_dir == state_dir / "sandbox"
    try:
        result = await tool.execute(
            "counter = 17\nprint('HEAD\\n' + '中文\\\\x00\\n' * 400000 + 'TAIL')",
            session_id="output-regression", timeout=30,
        )
        assert result.success, result.error
        assert len(result.content.encode("utf-8")) < OUTPUT_REPLY_BYTES
        path = _saved_path(result.content)
        assert result._artifact_evidence_files == (path,)
        assert "_artifact_evidence_files" not in result.model_dump()
        assert path.stat().st_size > 4 * 1024 * 1024
        data = path.read_bytes()
        assert data == ("HEAD\n" + "中文\\x00\n" * 400_000 + "TAIL\n").encode("utf-8")
        page = await ReadTool(str(tmp_path)).execute(str(path), offset=2, limit=1)
        assert page.success and "中文\\x00" in page.content
        assert _snapshot_workspace(str(tmp_path)) == set(), "Internal stdout must not become a generated artifact"
        next_result = await tool.execute("print(counter + 1)", session_id="output-regression", timeout=30)
        assert next_result.success and next_result.content == "18"
        assert len(list(path.parent.iterdir())) == 1
        from box_agent.tools.engine.artifact_results import _detect_file_artifacts, _snapshot_workspace_signatures
        before = _snapshot_workspace_signatures(str(tmp_path))
        result = await tool.execute(
            "from pathlib import Path\nPath('nested').mkdir(exist_ok=True)\n"
            "Path('nested/report.pdf').write_text('report')\n"
            "print('x' * 65530 + '\\nnested/report.pdf\\n' + 'y' * 100000)",
            session_id="output-regression", timeout=30,
        )
        assert result.success, result.error
        # The path is absent from the stdout preview but available as a file result.
        assert "nested/report.pdf" not in result.content.split("</persisted-output>")[0]
        assert result.content.endswith("[nested/report.pdf]")
        events = _detect_file_artifacts(
            "call", "execute_code", result._artifact_evidence_files, str(tmp_path),
            before, _snapshot_workspace_signatures(str(tmp_path)),
        )
        assert [event.filename for event in events] == ["report.pdf"]
    finally:
        await tool.shutdown_owned_sessions()
    assert not tool._sessions and not tool._retired_sessions


def test_rich_output_preserves_order_and_stores_one_representation(tmp_path):
    import base64
    import io
    from PIL import Image

    png = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(png, format="PNG")
    session = JupyterKernelSession("s", tmp_path, object())
    session._kc = _OutputKernelClient([
        {"msg_type": "stream", "content": {"name": "stdout", "text": "start"}},
        {"msg_type": "display_data", "content": {"data": {"text/plain": "table", "text/html": "<table>duplicate</table>"}}},
        {"msg_type": "display_data", "content": {"data": {
            "image/png": base64.b64encode(png.getvalue()).decode(), "text/plain": "redundant"}}},
        {"msg_type": "execute_result", "content": {"data": {"text/plain": "42"}}},
    ])
    result = session.execute("plot()")
    image, = result.images
    assert (tmp_path / image).read_bytes() == png.getvalue()
    assert result.output.strip() == f"start\ntable\n[{image}]\n42"


def test_traceback_stays_inline_when_rich_display_storage_fails(tmp_path):
    (tmp_path / ".box-agent").write_text("already occupied")
    session = JupyterKernelSession("s", tmp_path, object())
    session._kc = _OutputKernelClient([
        {"msg_type": "stream", "content": {"name": "stdout", "text": "progress\n"}},
        {"msg_type": "display_data", "content": {"data": {"image/png": "aGk=", "text/plain": "chart"}}},
        {"msg_type": "error", "content": {
            "ename": "ValueError", "evalue": "bad row",
            "traceback": ["Cell In[4], line 2\n----> 2 validate(data)", "full diagnostic", "ValueError: bad row"],
        }},
    ])
    result = session.execute("\nprint('progress')\nvalidate(data)")
    assert "progress" in result.output and "chart" in result.output and not result.images
    assert "line 2" in result.error and "validate(data)" in result.error
    assert "full diagnostic" in result.error and "Could not save traceback" not in result.error
    assert result.error.count("ValueError: bad row") == 1


@pytest.mark.parametrize("channel", ["iopub", "shell"])
def test_short_traceback_is_returned_without_creating_a_file(tmp_path, channel):
    statement = "assert rank == 5 and int((r < top).sum()) == 6"
    error = {
        "status": "error", "ename": "AssertionError", "evalue": "",
        "traceback": [
            "AssertionError                            Traceback (most recent call last)",
            "\x1b[31mCell In[18], line 9\x1b[0m",
            "      8 rank = int((r > top).sum()) + 1",
            f"----> 9 {statement}", "AssertionError: ",
        ],
    }

    class Client(_OutputKernelClient):
        def get_shell_msg(self, timeout):
            return {"content": error}

    session = JupyterKernelSession("s", tmp_path, object())
    session._kc = Client([{"msg_type": "error", "content": error}] if channel == "iopub" else [])
    result = session.execute("pass\n" * 8 + statement)
    assert result.status.value == "failed"
    assert "Cell In[18], line 9" in result.error and "rank = int(" in result.error
    assert result.error.count("AssertionError:") == result.error.count(statement) == 1
    assert "\x1b" not in result.error and "traceback-" not in result.error
    assert compact_output("", tmp_path, error=result.error) == f"Error: AssertionError\nLine 9: {statement}"
    assert not list(tmp_path.rglob("*.txt"))


def test_model_traceback_keeps_user_frames_and_only_removes_library_context(tmp_path):
    trace = (
        "TypeError                                 Traceback (most recent call last)\n"
        "Cell In[15], line 4\n"
        "      3 top=agg.iloc[0]\n"
        "----> 4 print(yuan(agg.gross_cents.sum()))\n\n"
        "Cell In[12], line 2, in yuan(c)\n"
        "----> 2 return convert(c)\n\n"
        f"File {tmp_path}/money.py:8, in convert(value)\n"
        "----> 8 return Decimal(value)\n"
        "TypeError: conversion from numpy.int64 to Decimal is not supported"
    )
    assert compact_output("totals\n", tmp_path, error=trace) == (
        "totals\n\nError: TypeError: conversion from numpy.int64 to Decimal is not supported\n"
        "Line 4: print(yuan(agg.gross_cents.sum()))\n"
        "Cell In[12], line 2, in yuan(c): return convert(c)\n"
        "money.py:8: return Decimal(value)"
    )


@pytest.mark.parametrize("spill", [False, True])
def test_model_traceback_keeps_permission_reason_and_deduplicates_caller(tmp_path, spill):
    caller = "df['utc'] = pd.to_datetime(df['ts'], utc=True)"
    message = "PermissionError: EXECUTE_CODE_READ_DENIED: '/usr/share/zoneinfo/UTC' is outside current grants."
    library = "File /runtime/lib/python3.12/site-packages/pandas/core/tools/datetimes.py:470, in convert()\n"
    capture = OutputCapture(tmp_path, "error")
    capture.append("PermissionError                           Traceback (most recent call last)\n")
    capture.append(f"Cell In[6], line 4\n----> 4 {caller}\n\n")
    capture.append((library + "--> 470 result = array_strptime(arg)\n\n") * (350 if spill else 1))
    capture.append("Cell In[5], line 462, in _box_agent_check_read(path, reading)\n")
    capture.append("--> 462 raise PermissionError(path)\n")
    capture.append(f"Line 4: {caller}\n{message}\n")
    error = capture.finish(with_reference=True, preview_chars=1000)
    assert compact_output("", tmp_path, error=error) == f"Error: {message}\nLine 4: {caller}"
    raw = _saved_path(error).read_text() if spill else error
    assert library in raw and "_box_agent_check_read" in raw


@pytest.mark.parametrize("diagnostic", [
    "  Cell In[3], line 30\n    df.sort_values?\n                  ^\nSyntaxError: invalid syntax",
    "ValueError   Traceback (most recent call last)\nCell In[1], line 1\ncustom diagnostic\nValueError: bad",
    "KeyError   Traceback (most recent call last)\nCell In[1], line 1\n----> 1 d[k]\nKeyError: k\n\n"
    "The above exception was the direct cause of the following exception:\n\nValueError: invalid key",
])
def test_unknown_chained_and_syntax_diagnostics_preserve_all_text(tmp_path, diagnostic):
    assert compact_output("", tmp_path, error=diagnostic) is None
    assert compact_output(diagnostic, tmp_path) is None


def test_syntax_error_keeps_the_caret_and_expanded_diagnostic_once(tmp_path):
    session = JupyterKernelSession("s", tmp_path, object())
    session._kc = _OutputKernelClient([{"msg_type": "error", "content": {
        "ename": "SyntaxError", "evalue": "\x1b[31minvalid syntax\x1b[0m (cell.py, line 1)",
        "traceback": ["Cell In[3], line 1", "    df.sort_values?", "                  ^",
                      "SyntaxError: invalid syntax"],
    }}])
    result = session.execute("df.sort_values?")
    assert result.error.count("SyntaxError:") == 1 and "df.sort_values?" in result.error
    assert "^\nSyntaxError: invalid syntax (cell.py, line 1)" in result.error
    assert "\x1b" not in result.error


def test_shell_only_error_and_unrelated_replies(tmp_path):
    class Client(_OutputKernelClient):
        def get_shell_msg(self, timeout):
            if not getattr(self, "stale", False):
                self.stale = True
                return {"parent_header": {"msg_id": "old"}, "content": {"status": "ok"}}
            return {"content": {"status": "error", "ename": "ValueError", "evalue": "shell diagnostic"}}

    session = JupyterKernelSession("s", tmp_path, object())
    session._kc = Client([{"msg_type": "stream", "content": {"name": "stdout", "text": "first"}}])
    result = session.execute("code")
    assert result.status.value == "failed"
    assert result.error == "ValueError: shell diagnostic" and result.output == "first"


@pytest.mark.parametrize("count", [2, 3])
def test_pingfang_weight_fallback_keeps_effective_weight_without_a_receipt(tmp_path, count):
    """The two observed macOS Matplotlib fallback counts, without user data."""
    from box_agent.tools.jupyter_output import compact_output

    warning = "findfont: Failed to find font weight bold for PingFang SC, now using 600.\n"
    directory = tmp_path / ".box-agent" / "tool-results"
    assert compact_output(warning, directory) is None
    raw = warning * count
    reply = compact_output(raw, directory)
    assert reply.count("PingFang SC") == 1
    assert "bold" in reply and "600" in reply and f"×{count}" in reply
    assert len(reply) < len(raw)
    assert not directory.exists() and "Full output saved to:" not in reply


def test_pil_repr_keeps_mode_and_dimensions_without_memory_address(tmp_path):
    from PIL import Image
    from box_agent.tools.jupyter_output import compact_output

    image = Image.new("RGB", (1024, 768))
    raw = repr(image)
    reply = compact_output(raw, tmp_path / ".box-agent" / "tool-results")
    assert "0x" not in reply and "PIL.Image" in reply and image.mode in reply
    assert f"{image.width}x{image.height}" in reply
    assert not list(tmp_path.iterdir()) and "Full output saved to:" not in reply


def test_numeric_warnings_are_not_font_noise(tmp_path):
    from box_agent.tools.jupyter_output import compact_output

    # These are separate numerical diagnostics even when one operation triggers both.
    text = "RuntimeWarning: Mean of empty slice\nRuntimeWarning: invalid value encountered in divide\n"
    assert compact_output(text, tmp_path / ".box-agent" / "tool-results") is None
    assert not list(tmp_path.iterdir())


def test_matplotlib_glyph_warnings_retain_source_characters_and_result(tmp_path):
    from box_agent.tools.jupyter_output import compact_output

    # Matplotlib emits one warning and one source excerpt per missing glyph.
    source = "  fig.tight_layout()\n"
    warnings = "".join(
        f"/tmp/ipykernel_123/123.py:19: UserWarning: Glyph {ord(ch)} "
        f"(\\N{{CJK UNIFIED IDEOGRAPH-{ord(ch):X}}}) missing from font(s) DejaVu Sans.\n{source}"
        for ch in "每周转化率"
    )
    table = "12 rows, signups=606, converted=259\n" * 2
    reply = compact_output(warnings + table, tmp_path)
    assert "19" in reply and "DejaVu Sans" in reply and "每周转化率" in reply and "×5" in reply
    assert reply.count(source) == 1
    assert reply.endswith(table.rstrip())


@pytest.mark.parametrize("prefix_size", [0, 65520])
def test_embedded_image_from_file_preserves_surrounding_text(tmp_path, prefix_size):
    import base64
    import io
    import random

    from PIL import Image

    # Keep the payload larger than the capture limit without a bundled video sample.
    buffer = io.BytesIO()
    pixels = random.Random(42).randbytes(1024 * 768 * 3)
    Image.frombytes("RGB", (1024, 768), pixels).save(buffer, format="JPEG")
    assert buffer.tell() > OUTPUT_REPLY_BYTES
    data = base64.b64encode(buffer.getvalue()).decode()
    prefix = " " * prefix_size + '<img src="'
    suffix = '" alt="asphalt">\nverified'
    capture = OutputCapture(tmp_path)
    capture.append(prefix + "data:image/jpeg;base64," + data + suffix)
    reply = compact_output(capture.finish(with_reference=True), tmp_path)
    if callable(reply):
        reply = "".join(reply())
    assert reply == prefix + "[image data]" + suffix

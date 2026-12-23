import pytest

from box_agent.core import run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.events import ArtifactEvent, ToolCallResult
from box_agent.artifact_publication import metadata_path, write_metadata
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.file_tools import WriteTool


@pytest.fixture(autouse=True)
def posix_shell_for_posix_commands(posix_shell):
    pass


def make_symlink(link, target, **kwargs):
    try:
        link.symlink_to(target, **kwargs)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows account lacks symbolic-link privilege")
        raise


@pytest.mark.asyncio
async def test_bash_created_files_require_ordinary_cleanup_approval(tmp_path):
    tool = BashTool(workspace_dir=str(tmp_path))
    assert (await tool.execute(command="printf image > qa.png")).success
    result = await tool.execute(command="rm -f qa.png")
    assert result.permission_request["requested_scope"] == "dangerous_command"
    assert (tmp_path / "qa.png").read_bytes() == b"image"


def register_temporary_file(tool, path):
    path.write_bytes(b"image")
    tool.owned_file_cleanup.record(str(path))


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True])
@pytest.mark.parametrize("reference", ["brackets", "plain-path"])
async def test_displayed_qa_image_can_be_cleaned_in_full_access(
    tmp_path, parallel_safe, reference,
):
    path = tmp_path / "qa-report-full.png"

    class Screenshot(Tool):
        name = "screenshot"
        description = "Save a QA screenshot."
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            path.write_bytes(b"QA screenshot")
            content = f"[{path}]" if reference == "brackets" else f"Screenshot persisted to {path}"
            return ToolResult(success=True, content=content)

    producer = Screenshot()
    producer.parallel_safe = parallel_safe
    bash = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)

    class LLM:
        step = 0

        async def generate_stream(self, **kwargs):
            self.step += 1
            if self.step <= 2:
                name, args = ("screenshot", {}) if self.step == 1 else (
                    "bash", {"command": "rm -f qa-report-full.png && echo cleaned"},
                )
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id=str(self.step), type="function", function=FunctionCall(
                        name=name, arguments=args,
                    )),
                ])
            else:
                yield StreamEvent(type="finish", finish_reason="stop")

    events = [event async for event in run_agent_loop(
        llm=LLM(), tools={producer.name: producer, "bash": bash},
        messages=[Message(role="user", content="Produce and check the report")],
        workspace_dir=str(tmp_path), max_steps=3,
    )]
    images = [event for event in events if isinstance(event, ArtifactEvent)]
    assert len(images) == 1
    assert images[0].kind == "image"
    assert images[0].placement == "supporting"
    result = next(event for event in events if isinstance(event, ToolCallResult) and event.tool_name == "bash")
    assert result.success, result.error
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "rm -f qa/preview.png",
    "cd ./qa && rm -f preview.png && echo cleaned",
    "rm -f qa/*.png",
    "rm -rf qa",
    "rm -f qa/.preview.png.artifact.json && rm -f qa/preview.png",
])
async def test_published_image_requires_ordinary_approval_for_cleanup(tmp_path, command):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.engine.execution import invoke_tool_once

    folder = tmp_path / "qa"
    folder.mkdir()
    path = folder / "preview.png"
    path.write_bytes(b"displayed QA")
    write_metadata(path, {"type": "artifact"})
    bash = BashTool(workspace_dir=str(tmp_path))

    result = await invoke_tool_once(bash, {"command": command}, ToolInvocationContext())

    assert not result.success
    assert result.permission_request["requested_scope"] == "dangerous_command"
    assert "chat_reference_delete" not in result.permission_request
    assert path.read_bytes() == b"displayed QA"
    assert metadata_path(path).exists()


@pytest.mark.asyncio
async def test_registered_image_with_quoted_brackets_uses_ordinary_approval(tmp_path):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.engine.execution import invoke_tool_once

    path = tmp_path / "QA 图 [1].png"
    path.write_bytes(b"displayed QA")
    bash = BashTool(workspace_dir=str(tmp_path))
    bash.owned_file_cleanup.record(str(path))

    result = await invoke_tool_once(
        bash, {"command": "rm -f 'QA 图 [1].png'"}, ToolInvocationContext(),
    )

    assert not result.success
    assert result.permission_request["requested_scope"] == "dangerous_command"
    assert "chat_reference_delete" not in result.permission_request
    assert path.read_bytes() == b"displayed QA"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["foreign-session", "modified", "replaced", "published", "symlink", "hardlink"])
async def test_cleanup_never_adopts_foreign_changed_or_published_files(tmp_path, change):
    tool = BashTool(workspace_dir=str(tmp_path))
    path = tmp_path / "qa.png"
    register_temporary_file(tool, path)
    if change == "foreign-session":
        tool = BashTool(workspace_dir=str(tmp_path))
    elif change == "modified":
        path.write_text("another task's revision")
    elif change == "replaced":
        replacement = tmp_path / "replacement"
        replacement.write_text("image")
        replacement.replace(path)
    elif change == "published":
        (tmp_path / ".qa.png.artifact.json").write_text('{"type":"artifact"}')
    elif change == "symlink":
        path.unlink()
        other = tmp_path / "user.png"
        other.write_text("user data")
        make_symlink(path, other)
    elif change == "hardlink":
        (tmp_path / "alias.png").hardlink_to(path)
    result = await tool.execute(command="rm -f qa.png")
    assert not result.success
    assert result.permission_request is not None
    assert path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "rm -rf .", "rm *.png", "rm qa.png user.txt", "rm qa.png && rm user.txt",
    "cd missing || rm qa.png", "rm qa.png; rm user.txt", "rm qa.png | sh",
    "sudo rm qa.png", "sh -c 'rm qa.png'", "rm qa.png > user.txt",
    "X=qa.png && rm $X", "rm qa.png && kill 12345",
    "cd nested/.. && rm qa.png", "rm nested/../qa.png", "cd nested && rm qa.png",
])
async def test_cleanup_exception_does_not_weaken_other_dangerous_commands(tmp_path, command):
    tool = BashTool(workspace_dir=str(tmp_path))
    (tmp_path / "user.txt").write_text("user data")
    register_temporary_file(tool, tmp_path / "qa.png")
    result = await tool.execute(command=command)
    assert not result.success
    assert result.permission_request is not None
    assert (tmp_path / "qa.png").exists()
    assert (tmp_path / "user.txt").read_text() == "user data"


@pytest.mark.asyncio
async def test_registered_screenshots_can_be_cleaned_without_approval(tmp_path):
    task = tmp_path / "report"
    task.mkdir()
    tool = BashTool(workspace_dir=str(tmp_path))
    for name in ("top.png", "mid.png"):
        register_temporary_file(tool, task / name)
    result = await tool.execute(command="cd ./report && rm -f top.png mid.png && ls -la")
    assert result.success and result.permission_request is None
    assert not list(task.iterdir())


@pytest.mark.asyncio
async def test_cleanup_proof_does_not_bypass_revoked_write_permission(tmp_path):
    from types import SimpleNamespace
    tool = BashTool(workspace_dir=str(tmp_path))
    register_temporary_file(tool, tmp_path / "qa.png")

    class ReadOnly:
        def check(self, **kwargs):
            return SimpleNamespace(allowed=False, reason="read-only workspace", permission_request=None)

    tool._perm = ReadOnly()
    result = await tool.execute(command="rm qa.png")
    assert not result.success
    assert "read-only workspace" in result.error
    assert (tmp_path / "qa.png").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("temporary", [False, True])
async def test_only_explicit_temporary_creation_allows_cleanup(tmp_path, existing, temporary):
    if existing:
        (tmp_path / "part.py").write_text("original")
    bash = BashTool(workspace_dir=str(tmp_path))
    writer = WriteTool(workspace_dir=str(tmp_path))

    class LLM:
        step = 0

        async def generate_stream(self, **kwargs):
            self.step += 1
            if self.step <= 2:
                name, arguments = (("write_file", {"path": "part.py", "content": "pass", "temporary": temporary})
                                   if self.step == 1 else ("bash", {"command": "rm part.py"}))
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id=str(self.step), type="function", function=FunctionCall(
                        name=name, arguments=arguments,
                    )),
                ])
            else:
                yield StreamEvent(type="finish", finish_reason="stop")

    events = [event async for event in run_agent_loop(
        llm=LLM(), tools={"write_file": writer, "bash": bash},
        messages=[Message(role="user", content="Create and clean a temporary script")],
        workspace_dir=str(tmp_path), max_steps=3,
    )]
    results = [e for e in events if isinstance(e, ToolCallResult) and e.tool_name == "bash"]
    assert results
    allowed = temporary and not existing
    assert results[0].success is allowed
    assert (tmp_path / "part.py").exists() is (not allowed)


@pytest.mark.asyncio
@pytest.mark.parametrize("variable", ["HYPERFRAMES_BROWSER_PATH", "PRODUCER_HEADLESS_SHELL_PATH"])
async def test_verified_host_browser_executes_without_dangerous_command_prompt(tmp_path, variable):
    browser = tmp_path / "browser"
    browser.write_text("#!/bin/sh\nprintf screenshot-ok\n")
    browser.chmod(0o755)
    tool = BashTool(workspace_dir=str(tmp_path), runtime_env={variable: browser.as_posix()})
    result = await tool.execute(command=f'"${variable}" --headless')
    assert result.success, result.error
    assert result.permission_request is None
    assert result.stdout == "screenshot-ok"
    result = await tool.execute(command=f'{variable}=rm; "${variable}" --headless')
    assert not result.success
    assert result.permission_request is not None


@pytest.mark.asyncio
async def test_unverified_host_browser_still_requires_approval(tmp_path):
    tool = BashTool(workspace_dir=str(tmp_path), runtime_env={"HYPERFRAMES_BROWSER_PATH": str(tmp_path / "missing")})
    result = await tool.execute(command='"$HYPERFRAMES_BROWSER_PATH" --headless')
    assert not result.success
    assert result.permission_request is not None


@pytest.mark.asyncio
async def test_recursive_qa_cleanup_still_requires_approval_with_declared_files(tmp_path):
    visual = tmp_path / "qa" / "visual"
    visual.mkdir(parents=True)
    existing = visual / "existing.png"
    existing.write_bytes(b"another task's preview")
    tool = BashTool(workspace_dir=str(tmp_path))
    register_temporary_file(tool, visual / "crop.png")

    result = await tool.execute(command="rm -rf qa/visual && ls qa | head -30")

    assert not result.success
    assert result.permission_request is not None
    assert existing.read_bytes() == b"another task's preview"
    assert (visual / "crop.png").read_bytes() == b"image"

"""The interactive CLI asks before a tool leaves the workspace and honors the answer."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent import cli, cli_permissions
from box_agent.cli_permissions import CLIPermissionNegotiator
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.llm.llm_wrapper import LLMClient
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.tools.permissions import GrantStore


@pytest.mark.parametrize("stop", [False, True])
async def test_cli_serializes_overlapping_assistant_questions(monkeypatch, capsys, stop):
    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from box_agent.cli_input import watch_escape
    from box_agent.run_control import CancellablePermissionNegotiator, RunControl

    monkeypatch.setenv("TERM", "xterm")
    control = RunControl()
    host = CancellablePermissionNegotiator(CLIPermissionNegotiator(GrantStore()), control)

    async def ask(title):
        call = SimpleNamespace(title=title, locations=[], raw_input=None, content=[])
        options = [SimpleNamespace(name=title, option_id=title)]
        return await host.ask_code_assistant("Codex", call, options)

    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        with watch_escape(terminal, control.request_cancel):
            first = asyncio.create_task(ask("first"))
            second = asyncio.create_task(ask("second"))
            try:
                # Let both cancellation wrappers start their host operations.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                shown = capsys.readouterr().out
                assert "first" in shown and "second" not in shown
                if stop:
                    terminal.send_text("\x1b")
                    assert await asyncio.wait_for(asyncio.gather(first, second), 4) == [None, None]
                    assert await control.wait_cleanup(2)
                    assert "second" not in capsys.readouterr().out
                else:
                    terminal.send_text("1\r")
                    assert (await asyncio.wait_for(first, 3)).outcome.option_id == "first"
                    assert not second.done() and "second" in capsys.readouterr().out
                    terminal.send_text("1\r")
                    assert (await asyncio.wait_for(second, 3)).outcome.option_id == "second"
            finally:
                control.request_cancel()
                await asyncio.gather(first, second, return_exceptions=True)
                await control.wait_cleanup(2)
        terminal.send_text("next\r")
        assert await asyncio.wait_for(PromptSession().prompt_async(), 3) == "next"


@pytest.mark.skipif(os.name == "nt", reason="requires a POSIX pseudo-terminal")
async def test_cancelled_cli_choice_releases_the_terminal_for_the_next_message():
    import select
    import termios

    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_input
    from prompt_toolkit.output import DummyOutput

    from box_agent.cli_input import watch_escape

    master, slave = os.openpty()
    with os.fdopen(master, "wb", buffering=0) as keyboard, os.fdopen(slave, "r") as tty:
        original = termios.tcgetattr(tty)
        terminal = create_input(tty)
        cancelled = asyncio.Event()
        with create_app_session(input=terminal, output=DummyOutput()):
            with watch_escape(terminal, cancelled.set):
                question = asyncio.create_task(cli_permissions._prompt_choice())
                await asyncio.sleep(0)
                assert not question.done()
                question.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await question
                keyboard.write(b"\x1b")
                await asyncio.wait_for(cancelled.wait(), 3)
            # A readiness check also lets macOS clear PENDIN on return to canonical mode.
            assert not select.select([tty], [], [], 0)[0]
            assert termios.tcgetattr(tty) == original
            keyboard.write(b"next message\r")
            assert await asyncio.wait_for(PromptSession().prompt_async(), 3) == "next message"
            assert not select.select([tty], [], [], 0)[0]
            assert termios.tcgetattr(tty) == original


def _answer(monkeypatch, *choices):
    """Queue terminal answers; asking more often than expected fails the test."""
    pending = list(choices)

    async def prompt_choice():
        return pending.pop(0)

    monkeypatch.setattr(cli_permissions, "_prompt_choice", prompt_choice)
    return pending


@pytest.mark.parametrize("choice, allowed, remembered", [
    ("1", True, False), ("2", True, True), ("3", False, False), ("", False, False), ("9", False, False),
])
async def test_filesystem_answer_sets_the_grant_and_its_lifetime(tmp_path, monkeypatch, choice, allowed, remembered):
    store = GrantStore()
    pending = _answer(monkeypatch, choice)
    target = tmp_path / "shared" / "report.md"
    target.parent.mkdir()
    request = {"scope": "filesystem", "path": str(target), "reason": "outside the workspace"}

    assert await CLIPermissionNegotiator(store).negotiate(request) is allowed
    assert pending == []
    assert store.has_filesystem_dir_grant(target) is allowed
    assert not store.has_filesystem_dir_grant(tmp_path / "other" / "file.md")  # only the containing directory
    store.clear_prompt_grants()
    assert store.has_filesystem_dir_grant(target) is remembered
    if remembered:
        assert await CLIPermissionNegotiator(store).negotiate(request)  # no second question


async def test_dangerous_command_is_asked_every_time(monkeypatch):
    """Approving one command must never approve the next."""
    _answer(monkeypatch, "1", "2")
    negotiator = CLIPermissionNegotiator(GrantStore())
    request = {"scope": "safety", "command": "rm -rf build", "reason": "deletes files", "persistent_supported": False}

    assert await negotiator.negotiate(request)
    assert not await negotiator.negotiate(request)  # "2" is reject when the session option is hidden


class _WritesOutside:
    def __init__(self, path):
        self.path, self.calls = path, 0

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                id="write-1", type="function",
                function=FunctionCall(name="write_file", arguments={"path": str(self.path), "content": "shared"}),
            )])
            return
        yield StreamEvent(type="text", delta="Finished.")
        yield StreamEvent(type="finish", finish_reason="stop")

    async def generate(self, **kwargs):
        return LLMResponse(content="{}", finish_reason="stop")


@pytest.mark.parametrize("choice, written", [("1", True), ("3", False)])
@pytest.mark.parametrize("interactive", [True, False])
async def test_cli_session_asks_before_writing_outside_the_workspace(
    tmp_path, monkeypatch, choice, written, interactive,
):
    # Only paths under the user's home are negotiable; anything else is denied outright.
    # (tmp_path itself is BOX_AGENT_HOME here, which tools may write without asking.)
    outside = Path.home() / "Documents" / "shared.txt"
    outside.parent.mkdir()
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Use the offered tools. {SANDBOX_INFO}\n", encoding="utf-8")
    config = Config(
        llm=LLMConfig(api_key="fixture-only", retry={"enabled": False}),
        agent=AgentConfig(
            workspace_dir=str(tmp_path / "workspace"), max_steps=4, system_prompt_path=str(prompt),
            enable_memory=False, enable_memory_extraction=False, memory_maintainer_enabled=False,
            memory_promotion_proposal_enabled=False,
        ),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_bash=False, enable_todo=False,
                          enable_sub_agent=False, allow_full_access=False),
    )
    provider = _WritesOutside(outside)
    typed = ["Save the shared file", "/exit"]

    class Terminal:
        def __init__(self, **kwargs):
            pass

        async def prompt_async(self, *args, **kwargs):
            return typed.pop(0)

    def client_factory(**kwargs):
        client = LLMClient(**kwargs)
        client._client = provider
        return client

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(cli.Config, "get_default_config_path", staticmethod(lambda: prompt))
    monkeypatch.setattr(cli.Config, "from_yaml", staticmethod(lambda path: config))
    monkeypatch.setattr(cli, "LLMClient", client_factory)
    monkeypatch.setattr(cli, "PromptSession", Terminal)
    monkeypatch.setattr(cli, "build_cli_env_context", lambda: None)
    pending = _answer(monkeypatch, choice)

    await cli.run_agent(
        tmp_path / "workspace", task=None if interactive else "Save the shared file",
        sandbox_mode=False, verify_api=False, goal_autopilot_enabled=False,
    )

    assert provider.calls >= 2
    if interactive:
        assert pending == []
        assert outside.exists() is written
    else:
        assert pending == [choice]  # --task never blocks on a question
        assert not outside.exists()


async def test_rejected_path_is_not_asked_again_until_next_prompt(tmp_path, monkeypatch):
    store = GrantStore()
    pending = _answer(monkeypatch, "3", "1")
    request = {"scope": "filesystem", "path": str(tmp_path / "report.docx")}
    negotiator = CLIPermissionNegotiator(store)
    assert not await negotiator.negotiate(request)
    assert not await negotiator.negotiate({**request, "reason": "copy"})
    assert pending == ["1"]
    store.clear_prompt_grants()
    assert await negotiator.negotiate(request)

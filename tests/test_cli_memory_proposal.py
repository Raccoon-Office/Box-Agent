"""Terminal answers to a memory promotion proposal reach the memory files as chosen."""

from __future__ import annotations

import pytest

from box_agent import cli, cli_memory_proposal
from box_agent.cli_memory_proposal import CLIMemoryProposalNegotiator
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.events import MemoryPromotionCandidate, MemoryPromotionPlan, MemoryProposalEvent
from box_agent.llm.llm_wrapper import LLMClient
from box_agent.memory import MemoryManager, _new_entry, write_context_file
from box_agent.schema import LLMResponse, StreamEvent


def _seed(manager, *contents):
    entries = [_new_entry(content, source="tool", topic="preferences") for content in contents]
    for entry in entries:
        entry.hits = 99
    write_context_file(manager.context_file, entries)
    return entries


def _answer(monkeypatch, *choices):
    """Queue terminal answers; asking more often than expected fails the test."""
    pending = list(choices)

    async def prompt(_text):
        return pending.pop(0)

    monkeypatch.setattr(cli_memory_proposal, "_prompt", prompt)
    return pending


def _remaining(manager):
    return {entry.content: entry.core_status for entry in manager._read_context_entries()}


async def test_each_candidate_follows_its_own_answer(tmp_path, monkeypatch, capsys):
    manager = MemoryManager(memory_dir=str(tmp_path))
    entries = _seed(manager, "- pin me", "- skip me", "- reject me", "- unclear answer")
    pending = _answer(monkeypatch, "1", "", "3", "what?")

    await CLIMemoryProposalNegotiator(manager).negotiate(MemoryProposalEvent(candidates=tuple(
        MemoryPromotionCandidate(entry.id, entry.content, entry.hits, entry.confidence) for entry in entries
    )))

    assert pending == []
    assert manager.read_core().strip() == "- pin me"
    # Anything but an explicit pin or reject leaves the entry alone.
    assert _remaining(manager) == {
        "- skip me": "none", "- reject me": "rejected", "- unclear answer": "none",
    }
    assert "pinned=1 rejected=1 skipped=2" in capsys.readouterr().out


@pytest.mark.parametrize("choice, core, remaining", [
    ("1", "- merged rule", {"- unrelated": "none"}),
    ("2", "- old rule", {"- draft": "rejected", "- unrelated": "none"}),
    ("", "- old rule", {"- draft": "none", "- unrelated": "none"}),
])
async def test_drafted_plan_is_shown_as_a_diff_and_applied_only_on_approval(
    tmp_path, monkeypatch, capsys, choice, core, remaining,
):
    manager = MemoryManager(memory_dir=str(tmp_path))
    manager.write_core("- old rule")
    draft, _ = _seed(manager, "- draft", "- unrelated")
    _answer(monkeypatch, choice)

    await CLIMemoryProposalNegotiator(manager).negotiate(MemoryProposalEvent(candidates=(), plan=MemoryPromotionPlan(
        current_core="- old rule", new_core="- merged rule",
        consumed_entry_ids=(draft.id,), rationale="same topic",
    )))

    shown = capsys.readouterr().out
    assert "-- old rule" in shown and "+- merged rule" in shown
    assert manager.read_core().strip() == core
    assert _remaining(manager) == remaining


class _Replies:
    async def generate_stream(self, messages, tools=None, **kwargs):
        yield StreamEvent(type="text", delta="Done.")
        yield StreamEvent(type="finish", finish_reason="stop")

    async def generate(self, **kwargs):
        return LLMResponse(content="{}", finish_reason="stop")  # no usable plan: ask per candidate


@pytest.fixture
def cli_session(tmp_path, monkeypatch):
    """A CLI with one promotable memory, returning ``(manager, run)``."""
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Help the user.\n", encoding="utf-8")
    config = Config(
        llm=LLMConfig(api_key="fixture-only", retry={"enabled": False}),
        agent=AgentConfig(
            workspace_dir=str(tmp_path / "workspace"), system_prompt_path=str(prompt), enable_memory=True,
            memory_dir=str(tmp_path / "memory"), enable_memory_extraction=False, memory_maintainer_enabled=False,
        ),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_bash=False),
    )
    manager = MemoryManager(memory_dir=str(tmp_path / "memory"))
    _seed(manager, "- prefers uv")

    def client_factory(**kwargs):
        client = LLMClient(**kwargs)
        client._client = _Replies()
        return client

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(cli.Config, "get_default_config_path", staticmethod(lambda: prompt))
    monkeypatch.setattr(cli.Config, "from_yaml", staticmethod(lambda path: config))
    monkeypatch.setattr(cli, "LLMClient", client_factory)
    monkeypatch.setattr(cli, "build_cli_env_context", lambda: None)

    async def run(*typed, task=None):
        pending = list(typed)

        class Terminal:
            def __init__(self, **kwargs):
                pass

            async def prompt_async(self, *args, **kwargs):
                return pending.pop(0)

        monkeypatch.setattr(cli, "PromptSession", Terminal)
        await cli.run_agent(
            tmp_path / "workspace", task=task, sandbox_mode=False, verify_api=False, goal_autopilot_enabled=False,
        )
        assert pending == []

    return manager, run


@pytest.mark.parametrize("choice, core, status", [("1", "- prefers uv", None), ("3", "", "rejected")])
async def test_memory_review_command_asks_and_saves(cli_session, monkeypatch, choice, core, status):
    manager, run = cli_session
    pending = _answer(monkeypatch, choice)

    await run("/memory review", "/exit")

    assert pending == []
    assert manager.read_core().strip() == core
    assert _remaining(manager) == ({} if status is None else {"- prefers uv": status})


async def test_stopping_memory_review_keeps_only_previous_answers(tmp_path, monkeypatch):
    manager = MemoryManager(memory_dir=str(tmp_path))
    entries = _seed(manager, "- pin me", "- cancelled", "- unasked")
    pending = _answer(monkeypatch, "1", None)
    await CLIMemoryProposalNegotiator(manager).negotiate(MemoryProposalEvent(candidates=tuple(
        MemoryPromotionCandidate(entry.id, entry.content, entry.hits, entry.confidence) for entry in entries
    )))
    assert not pending
    assert manager.read_core().strip() == "- pin me"
    assert _remaining(manager) == {"- cancelled": "none", "- unasked": "none"}


@pytest.mark.parametrize("command", ["/memory review", "Say done"])
@pytest.mark.parametrize("interruption", [KeyboardInterrupt, EOFError])
async def test_interrupted_memory_review_stops_at_the_current_candidate(
    cli_session, monkeypatch, capsys, command, interruption,
):
    from box_agent import cli_input

    manager, run = cli_session
    _seed(manager, "- first", "- second")
    prompts = []

    async def interrupt(self, text):
        prompts.append(text)
        raise interruption()

    monkeypatch.setattr(cli_input.PromptSession, "prompt_async", interrupt)
    await run(command, "/exit")
    assert len(prompts) == 1
    assert "[2/2]" not in capsys.readouterr().out
    assert not manager.read_core().strip()
    assert _remaining(manager) == {"- first": "none", "- second": "none"}


async def test_one_shot_task_leaves_the_proposal_for_the_next_interactive_session(cli_session, monkeypatch):
    manager, run = cli_session
    pending = _answer(monkeypatch, "1")

    await run(task="Say done")
    assert pending == ["1"]  # --task never asks
    assert manager._read_context_entries()[0].last_proposed == ""

    await run("Say done", "/exit")
    assert pending == []
    assert manager.read_core().strip() == "- prefers uv"

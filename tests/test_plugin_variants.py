"""A local comparison consumes one explicit grant, tied to its turn and card."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.schema import Message
from box_agent.tools.plugin_variants import (
    VARIANTS, VariantTurn, launch_variants, offer_variants, saved_variants, supported, variant_scope,
)
from box_agent.tools.sub_agent_tool import SubAgentTool


def settings(count=2, **changes):
    return dict({
        "plugin": "compare", "version": "1", "skill": "compare", "seconds": 90, "limit": 0, "blind": True,
        "format": "auto", "items": [
            {"style": str(i), "label": "Test", "binding": {"model": "private-" + str(i)}}
            for i in range(count)
        ],
    }, **changes)


def local_tool():
    return SimpleNamespace(
        standard_plugin={"id": "compare", "version": "1"}, standard_aux_pane=True,
        mcp_ui_resource_uri="ui://compare/main.html", standard_composer_skills={"compare"}, mcp_generation=1,
    )


def snapshot(ident):
    return {"toolCallId": "card", "result": {
        "_meta": {VARIANTS: {"id": ident}},
        "structuredContent": {"id": ident, "revision": 1, "access": "INTERNAL",
                              "status": "running", "brief": "Brief", "rows": []},
    }}


@pytest.mark.parametrize("invalid", [
    {"blind": 1}, {"items": [{}]}, {"items": [{"style": "x"}] * 7}, {"seconds": 0}, {"limit": -1},
    {"contextTurns": True}, {"contextTurns": 11}, {"format": "other"}, {"version": " " * 100 + "1"},
    {"items": [{"style": "x"}, {"style": "z", "binding": {"autoRouting": True}}]},
])
def test_invalid_settings(invalid):
    assert not supported(settings(**invalid), ("compare",))


async def test_grant_bound_to_explicit_turn_and_isolated_from_other_requests():
    tool = local_tool()
    context = SimpleNamespace(turn_id="one")
    assert offer_variants(tool, context) is None
    parent = SubAgentTool(llm=SimpleNamespace(), parent_tools={})
    current = Message(role="user", content="current")
    messages = [
        Message(role="system", content="excluded"),
        Message(role="user", content="too old"),
        Message(role="user", content="expanded", input_facts={"blocks": [
            {"type": "text", "text": "prior"}, {"type": "image", "source": "internal"}]}),
        Message(role="user", source="runtime", content="tool descriptors"),
        Message(role="tool", content="tool secret"),
        Message(role="assistant", content="reply", thinking="excluded"),
        current, Message(role="user", source="runtime", content="not history"),
    ]
    state = SimpleNamespace(agent=SimpleNamespace(messages=messages, tools={"sub_agent": parent}))
    plan = settings(contextTurns=1)
    async with variant_scope(state, plan, ("other",), "one", AsyncMock(), current_input=current):
        assert offer_variants(tool, context) is None
    async with variant_scope(state, plan, ("compare",), "one", AsyncMock(), current_input=current):
        turn = state.variant_turn
        assert turn.history == "user: prior\nassistant: reply"
        assert offer_variants(tool, SimpleNamespace(turn_id="two")) is None
        tool.standard_plugin["version"] = "2"
        assert offer_variants(tool, context) is None
        tool.standard_plugin["version"] = "1"
        grant = offer_variants(tool, context)
        assert "binding" not in json.dumps(grant) and "private-" not in json.dumps(grant)
        assert offer_variants(tool, context) == {"duplicate": True}
        for payload in ({"id": "wrong"}, {"tasks": ["one"]}, {"keys": ["A", "A"]}, {"tasks": ["one", ""]}):
            launch_variants(tool, "local", {"id": grant["id"], "tasks": ["one", "two"], "keys": ["B", "A"], **payload})
            assert not turn.tasks
    assert turn.closed and state.variant_turn is None and offer_variants(tool, context) is None
    async with variant_scope(state, settings(), ("compare",), "one", AsyncMock(), current_input=current):
        assert state.variant_turn.history == ""


async def test_cap_concurrency_isolate_failures_and_release_on_close(monkeypatch):
    blocked = asyncio.Event()
    running = []
    captured = []

    async def resolve(binding):
        model = binding["model"]
        if model == "private-1":
            raise TimeoutError
        return SimpleNamespace(model=model)

    async def worker(self, task):
        assert self._resolve_child_tools() == {}
        running.append(task)
        await blocked.wait()

    async def deliver(tool, scope, index, **msg):
        captured.append((index, msg))
        return True

    monkeypatch.setattr(SubAgentTool, "execute", worker)
    turn = VariantTurn(settings(6), "one", SubAgentTool(llm=None, parent_tools={}), resolve)
    turn._deliver = deliver
    turn.launch(local_tool(), "scope", {"id": turn.run_id, "keys": list("ABCDEF"), "tasks": list("abcdef")})
    await asyncio.sleep(0)
    assert running == list("acde")
    assert any(i == 1 and m.get("error") == "timeout" for i, m in captured)
    cancel = {"_meta": {VARIANTS: {"id": turn.run_id, "cancel": [0]}}}
    turn.control(snapshot("different"), cancel)
    await asyncio.sleep(0)
    assert not turn.tasks[0].done()
    turn.control(snapshot(turn.run_id), cancel)
    await asyncio.gather(turn.tasks[0], return_exceptions=True)
    assert turn.tasks[0].cancelled() and running == list("acdef")
    await turn.close()
    assert all(task.done() for task in turn.tasks)


async def test_retry_requires_matching_card_and_server_acknowledgment():
    turn = VariantTurn(settings(), "one", None, None)
    turn._run = AsyncMock()
    response = {"id": turn.run_id, "keys": ["B", "A"], "tasks": ["one", "two"]}
    turn.launch(local_tool(), "scope", response)
    await asyncio.gather(*turn.tasks)
    card = snapshot(turn.run_id)
    args = {"id": turn.run_id, "keys": ["B"]}
    assert turn.retry_index(card, args) == 0
    assert turn.retry_index(card, dict(args, target="other")) is None
    assert turn.retry_index(snapshot("other"), args) is None
    assert turn.retry_index(card, dict(args, keys=["A", "B"])) is None
    retry = {"_meta": {VARIANTS: {"id": turn.run_id, "retry": 0}}}
    turn.control(card, retry)
    turn.control(card, retry, retry=1)
    assert turn._run.call_count == 2
    turn.control(card, retry, retry=0)
    assert turn.retry_index(card, args) is None
    await asyncio.gather(*turn.tasks)
    assert turn._run.call_count == 3 and turn._run.call_args.args[2:] == (0, "one")
    await turn.close()
    assert turn.retry_index(card, args) is None


def test_read_only_uses_latest_matching_selection_without_capability_or_blind_labels():
    card = snapshot("mine")

    def event(revision, *, ident="mine", call="card", status="completed", **kwargs):
        return {"type": "mcp-app/interaction", "data": {
            "status": status, "toolCallId": call, "result": {
                "structuredContent": dict(id=ident, revision=revision, brief="Brief", rows=[
                    {"key": "A", "label": "Provider", "body": f"Answer {revision}", "state": "ready"},
                    {"key": "B", "body": "not ready", "state": "failed"},
                ], **kwargs),
            },
        }}

    events = [
        event(99), {"type": "mcp-app/snapshot", "data": card}, event(3), event(5), event(4),
        event(6, call="unrelated"), event(7, ident="history"), event(8, status="started"),
        {"type": "other", "data": ["ignored"]},
    ]
    assert saved_variants(card, events) == {"content": [{"type": "text", "text": "Brief\n\nA\nAnswer 5"}]}
    events.append(event(9, picked=["A"], note="Use this", revealed=True))
    assert saved_variants(card, events)["content"][0]["text"] == "Brief\n\n✓ A\n\nUse this\n\nA · Provider\nAnswer 9"
    assert saved_variants(card, events + [{"type": "surface/reset"}])["content"][0]["text"] == "Brief"
    other = {"result": {"structuredContent": {"normal": True}}}
    assert saved_variants(other, events) == other["result"]

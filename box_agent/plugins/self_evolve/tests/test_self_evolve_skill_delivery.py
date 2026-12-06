from hashlib import sha256

import pytest

from box_agent.agent_session import AgentSession
from box_agent.events import DoneEvent, StopReason
from box_agent.plugins.self_evolve import create_runtime
from box_agent.plugins.self_evolve.models import EXTRACTOR_VERSION
from box_agent.plugins.self_evolve.skill_delivery import SkillPages
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.session_context import HostBindings, SessionOptions
from box_agent.session_log import SessionLog
from box_agent.skill_context import read_reference
from box_agent.tools.skill_tool import GetSkillTool
from tests.test_agent_session import session_config
from tests.test_compaction_resource_retention import read, skill_context
from tests.test_skill_entry_boundaries import CapturingProvider, loader_at


def test_compaction_counts_retained_experience_before_restoring_skill_body(tmp_path):
    _, references, history = skill_context(tmp_path)
    read(references, history, "analysis")
    ordinary = references.compact_history(history, history, count_text_tokens=len)
    assert "ANALYSIS_BODY" in ordinary[-1].content
    budget = sum(len(message.content) for message in ordinary) + 8
    last_page = history[-1]
    section = "\n\n## 操作经验\n\n- " + "先核对路径。" * 200
    pages = SkillPages(references, {
        last_page.tool_call_id: {"chars": len(section), "sha256": sha256(section.encode()).hexdigest()},
    })
    history[-1] = last_page.model_copy(update={"content": last_page.content + section})

    def remaining_budget(messages):
        return max(0, budget - sum(len(message.content) for message in messages))

    compacted = pages.compact_history(history, history, budget_tokens=remaining_budget, count_text_tokens=len)

    tool_result = next(message for message in compacted if message.tool_call_id == last_page.tool_call_id)
    assert tool_result.content.endswith(section)
    assert "ANALYSIS_BODY" not in compacted[-1].content


class PagedSkillProvider(CapturingProvider):
    def __init__(self, tool_name):
        super().__init__()
        self.tool_name = tool_name

    def for_model(self, *args, **kwargs):
        return self

    async def generate(self, messages, **kwargs):
        assert kwargs["call_kind"] == "turn_continuation_judge"
        return LLMResponse(content='{"continue": false}', finish_reason="stop")

    async def generate_stream(self, messages, **kwargs):
        self.requests.append([message.model_copy(deep=True) for message in messages])
        if len(self.requests) == 1:
            call_id, offset, limit = "read-first", 0, 1
        elif len(self.requests) == 2:
            page = next(message for message in messages if message.tool_call_id == "read-first")
            call_id, offset, limit = "read-last", read_reference(page.content)[0]["next_offset"], 50
        else:
            yield StreamEvent(type="text", delta="The task is complete.")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
            id=call_id, type="function", function=FunctionCall(
                name=self.tool_name, arguments={"skill_name": "demo", "offset": offset, "limit": limit},
            ),
        )])


class DemoExperience:
    long_content = "先核对路径。" * 400

    def __init__(self, skill_revision):
        self.entities = ["demo", f"revision:{skill_revision}"]
        observation = {
            "observation_id": "O-1", "revision": 1, "memory_type": "operation_experience",
            "entities": self.entities, "fact_ids": ["F-1"], "scenario": "演示。", "content": "请核对。",
            "status": "active",
        }
        self.observations = [observation, {
            **observation, "observation_id": "O-2", "revision": 2, "fact_ids": ["F-1", "F-2"],
            "content": self.long_content,
        }]

    async def directory(self, kind, criteria):
        assert kind == "observations" and criteria["entities"] == ["demo"]
        return self.observations

    async def get(self, kind, ids):
        if kind == "observations":
            assert ids == ["O-1", "O-2"]
            return self.observations
        assert kind == "facts" and ids == ["F-1", "F-2"]
        return [
            {"fact_id": fid, "source_qa_id": "qa-1", "status": "active",
             "entities": self.entities, "extractor_version": EXTRACTOR_VERSION}
            for fid in ids
        ]

    async def aclose(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["assist", "shadow"])
@pytest.mark.parametrize("tool_name", ["get_skill", "skill_view"])
async def test_skill_recall_and_delivery_across_pages(tmp_path, monkeypatch, mode, tool_name):
    loader = loader_at(tmp_path / "skills")
    skill = loader.get_skill("demo")
    assert skill is not None
    skill_revision = sha256(skill.to_prompt().encode()).hexdigest()
    monkeypatch.setattr(
        "box_agent.plugins.self_evolve.runtime.MemSenseClient", lambda *args, **kwargs: DemoExperience(skill_revision),
    )
    config = session_config(tmp_path, max_steps=4)
    config.plugins["self_evolve"] = {
        "enabled": True, "mode": mode, "state_dir": str(tmp_path / "memory"),
    }
    provider = PagedSkillProvider(tool_name)
    log = SessionLog.create(tmp_path / "sessions", session_id="skill-pages", cwd=tmp_path)
    runtime = create_runtime(learn=False)
    try:
        session = await AgentSession.open(
            config=config, runtime=runtime, options=SessionOptions(workspace_dir=tmp_path),
            host=HostBindings(llm_client=provider, system_prompt="Read the skill.", skill_loader=loader,
                              tools=[GetSkillTool(loader)], session_log=log),
        )
        session.agent.add_user_message("Read the complete demo skill.")
        options = session.build_run_options(logger=None)
        events = [event async for event in session.run_events(options=options)]
        endings = [event.stop_reason for event in events if isinstance(event, DoneEvent)]
        assert endings == [StopReason.END_TURN]
        recalls = [event["data"] for event in log.events_of_type("experience/skill_recall")]
        delivered = [event["data"] for event in log.events_of_type("experience/operation_context")]
    finally:
        await runtime.aclose()
        log.close()

    assert len(provider.requests) == 3
    assert [(row["tool_call_id"], [obs["observation_id"] for obs in row["observations"]]) for row in recalls] == [
        ("read-first", ["O-1", "O-2"]), ("read-last", ["O-1", "O-2"]),
    ]
    section = (
        "\n\n## 操作经验\n\n以下经验来自以往操作，请结合当前任务和已有的工具反馈，判断哪些做法可以沿用。\n\n"
        f"- 演示。{DemoExperience.long_content}\n- 演示。请核对。"
    )
    first = next(message for message in provider.requests[1] if message.tool_call_id == "read-first")
    last = next(message for message in provider.requests[2] if message.tool_call_id == "read-last")
    assert first.role == last.role == "tool"
    assert "## 操作经验" not in first.content
    if mode == "assist":
        assert last.content.endswith(section)
        record, = delivered
        assert record["tool_call_id"] == "read-last"
        assert record["observations"] == [
            {"observation_id": "O-2", "revision": 2}, {"observation_id": "O-1", "revision": 1},
        ]
        assert record["sha256"] == sha256(section.encode()).hexdigest()
    else:
        assert "## 操作经验" not in last.content
        assert delivered == []

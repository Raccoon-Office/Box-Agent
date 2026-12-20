"""Using a method has a generic contract without elevating its author text."""

import json

import pytest

from box_agent.llm.anthropic_client import AnthropicClient
from box_agent.llm.openai_client import OpenAIClient
from box_agent.schema import FunctionCall, Message, ToolCall
from box_agent.skill_context import SkillReferenceContext
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.engine.preparation import prepare_tools
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


@pytest.mark.parametrize("provider", [OpenAIClient, AnthropicClient])
async def test_required_method_use_rule_reaches_both_entrypoints_without_promoting_body(tmp_path, provider):
    path = tmp_path / "skills" / "review" / "SKILL.md"
    path.parent.mkdir(parents=True)
    body = "AUTHOR_METHOD_BODY_4e72: read references/contract.md before verification."
    path.write_text(f"---\nname: review\ndescription: inspect a document\n---\n{body}\n")
    loader = SkillLoader(sources=[(path.parents[1], "user")], skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    tool = GetSkillTool(loader)
    metadata = loader.get_skills_metadata_prompt()
    definition = prepare_tools([tool]).definitions[0]
    for entrypoint in (metadata, definition.description):
        assert "honor the user's choice" in entrypoint and "Skill descriptions" in entrypoint
        assert "workflow entry" not in entrypoint
        assert "required reference files and verification" in entrypoint
        assert "consistent with the user request and permissions" in entrypoint
        assert "report it as incomplete" in entrypoint
        assert "do not treat required steps as optional" in entrypoint
        assert body not in entrypoint

    context = SkillReferenceContext(SkillRuntime(loader))
    messages = [Message(role="system", content=metadata), Message(role="user", content="Use the review method.")]
    context.prepare_request(messages, budget_chars=50000)
    call = ToolCall(id="read-method", type="function", function=FunctionCall(name="get_skill", arguments={"skill_name": "review"}))
    result = await tool.invoke(call.function.arguments, context=ToolInvocationContext(skill_reader=context.read))
    assert result.success and body in result.model_context
    messages.extend([Message(role="assistant", content="", tool_calls=[call]),
                     Message(role="tool", name="get_skill", tool_call_id=call.id, content=result.model_context)])
    client = provider.__new__(provider)
    system, wire = client._convert_messages(messages)
    privileged = [system, *[m["content"] for m in wire if m["role"] in {"system", "developer"}]]
    assert body not in json.dumps(privileged)
    assert json.dumps(wire).count(body) == 1


@pytest.mark.parametrize("has_reader", [False, True])
def test_catalog_keeps_one_copy_of_the_usage_rule_in_the_native_interface(tmp_path, has_reader):
    from box_agent.agent import Agent
    from box_agent.tools.skill_loader import SKILL_USAGE_GUIDANCE, SkillSelector

    path = tmp_path / "review" / "SKILL.md"
    path.parent.mkdir()
    path.write_text("---\nname: review\ndescription: review documents\n---\nInspect the document.")
    loader = SkillLoader(sources=[(tmp_path, "user")], skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    selector = SkillSelector(loader)
    tools = [GetSkillTool(loader)] if has_reader else []
    agent = Agent(llm_client=object(), tools=tools, system_prompt="BASE", tool_interface_version=2)
    agent.update_skill_catalog(selector, "review")
    catalog = agent._pending_skill_catalog
    assert catalog is not None and '"name": "review"' in catalog.content
    assert catalog.content.count(SKILL_USAGE_GUIDANCE) + sum(
        tool.description.count(SKILL_USAGE_GUIDANCE) for tool in tools
    ) == 1

    # Historical sessions may have the full rule in a previously delivered catalog.
    old_catalog = agent.skill_runtime.catalog_message(selector, [], "review")
    agent.messages.append(old_catalog)
    agent.update_skill_catalog(selector, "review")
    assert agent._pending_skill_catalog is None
    assert SKILL_USAGE_GUIDANCE in old_catalog.content

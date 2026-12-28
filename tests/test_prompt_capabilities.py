"""Restricted sessions must receive instructions for their actual tools."""
from pathlib import Path

import pytest

from box_agent.agent_session import AgentSession
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.prompt_capabilities import render_code_search_tools, resolve_capability_placeholders
from box_agent.session_context import HostBindings, SessionOptions
from box_agent.tools.request_user_input_tool import RequestUserInputTool
from box_agent.tools.setup import build_image_generation_prompt


@pytest.mark.parametrize("plan", [False, True])
def test_todo_guidance_follows_tool_availability(plan):
    tools = {"plan_write"} if plan else set()
    without = resolve_capability_placeholders("{PLANNING_TOOLS}", tools)
    assert without == ""

    prompt = resolve_capability_placeholders("{PLANNING_TOOLS}", tools | {"todo_write"})
    assert "plan_write" not in prompt and "plan_read" not in prompt
    assert prompt.count("主动使用 `todo_write` 跟踪进度") == 1
    assert "多个独立交付目标、复杂长流程或用户明确要求进度清单" in prompt
    assert "单一交付物的模板选择、内容生成、必要校验和发布视为一个完整任务，通常无需创建待办" in prompt
    assert "创建待办时提供 `task` 和 `status`，省略 `id`" in prompt
    assert "更新时使用工具返回的 `id`" in prompt
    assert "开始一项工作前标记进行中，完成后立即更新，不要在最后集中补记" in prompt
    assert "最终回复前核对已有清单与实际进度是否一致" in prompt
    assert "Todo 只记录进度" in prompt
    assert "criteria" not in prompt and "source" not in prompt


@pytest.mark.parametrize("tools", [frozenset(), frozenset({"read_file"}),
                                   frozenset({"search_files"}), frozenset({"glob", "grep"})])
def test_search_guidance_names_only_available_file_tools(tools):
    prompt = render_code_search_tools(tools)
    for name in {"read_file", "search_files", "glob", "grep"} - tools:
        assert f"`{name}`" not in prompt


def test_email_guidance_is_only_present_when_the_decoder_is_available():
    without = resolve_capability_placeholders('{FILE_OPERATIONS}', {'read_file'})
    with_email = resolve_capability_placeholders('{FILE_OPERATIONS}', {'read_file', 'read_email'})
    assert '`read_email`' not in without
    assert '`read_email`' in with_email
    assert 'attachment_index' not in with_email
    assert '`extract_email_attachment`' not in with_email
    with_extraction = resolve_capability_placeholders(
        '{FILE_OPERATIONS}', {'read_email', 'extract_email_attachment'},
    )
    assert '`extract_email_attachment`' in with_extraction
    assert 'attachment_index' in with_extraction


@pytest.mark.parametrize("tools,executor", [
    (None, "execute_code"),
    ({"read_file", "search_files", "query_jsonl", "execute_code", "bash"}, "execute_code"),
    ({"execute_code"}, "execute_code"),
    ({"read_file", "bash"}, "bash"),
])
def test_docx_guidance_routes_directly_to_available_python_execution(tools, executor):
    prompt = resolve_capability_placeholders("{FILE_OPERATIONS}", tools)
    rule = next(line for line in prompt.splitlines() if line.startswith("- DOCX"))

    assert f"直接用 `{executor}`" in rule
    assert "python-docx" in rule
    assert "from docx import Document" in rule
    assert "段落和表格" in rule
    assert "不要先用文本读取工具试读" in rule
    assert "style" in rule and "为空" in rule
    if executor == "bash":
        assert "`execute_code`" not in rule
        assert "应用托管 Python" in rule


@pytest.mark.parametrize("tools", [set(), {"read_file"}])
def test_docx_without_execution_reports_missing_parsing_capability(tools):
    prompt = resolve_capability_placeholders("{FILE_OPERATIONS}", tools)
    rule = next(line for line in prompt.splitlines() if line.startswith("- DOCX"))

    assert "缺少文档解析执行能力" in rule
    assert "提供文本" in rule
    assert "不要先用文本读取工具试读" in rule
    assert "`execute_code`" not in rule
    assert "`bash`" not in rule


def test_table_gate_guidance_requires_registered_validator():
    without = resolve_capability_placeholders('{FILE_OPERATIONS}', {'read_file', 'bash'})
    enabled = resolve_capability_placeholders('{FILE_OPERATIONS}', {'read_file', 'bash', 'validate_table'})
    assert '`validate_table`' not in without
    assert '`validate_table`' in enabled
    # The system prompt states when validation is required; parameter and
    # file-role details live once, in the tool schema the model already gets.
    assert '发现坏数据不影响继续' in enabled
    assert '不要为了通过校验修改输入文件' in enabled
    for detail in ('validation_complete', 'data_valid', 'transaction_v1', 'operation_ready', 'output_fields'):
        assert detail not in enabled
    from box_agent.tools.file.validate_table_tool import ValidateTableTool
    description = ValidateTableTool(".").description
    for detail in ('EOF', 'validation_complete', 'data_valid', 'Purpose is locked',
                   'Invalid input records never stop the task', 'not the correctness of output calculations'):
        assert detail in description


@pytest.mark.parametrize("tools,executor", [
    (None, "execute_code"),
    ({"read_file", "execute_code", "bash"}, "execute_code"),
    ({"execute_code"}, "execute_code"),
    ({"read_file", "bash"}, "bash"),
])
def test_large_table_guidance_requires_full_processing_and_validation(tools, executor):
    prompt = resolve_capability_placeholders("{FILE_OPERATIONS}", tools)
    table_rule = next(line for line in prompt.splitlines() if line.startswith("- 大表计算"))

    assert f"`{executor}`" in table_rule
    assert "表头、少量样例和数据概况" in table_rule
    assert "全部输入记录" in table_rule
    assert "可分块" in table_rule
    assert "预览不代表全量处理" in table_rule
    assert "不得静默跳过" in table_rule
    assert "解析错误" in table_rule
    assert "记录数" in table_rule
    assert "全部最终产物" in table_rule
    assert "一轮完整回读" in table_rule
    assert "同时满足保存后和交付前的核验" in table_rule
    assert "输入未改变且验收项已覆盖" in table_rule
    assert "全部数值结论" in table_rule
    assert "新增数字须先补计算与断言" in table_rule
    assert "单位和币种只能依据输入或用户说明" in table_rule
    assert "不得默认添加元、人民币等单位" in table_rule
    assert "逐条语义审阅" in table_rule
    assert "指定全文" in table_rule
    if executor == "bash":
        assert "`execute_code`" not in table_rule
        assert "已有 Python" in table_rule
    if tools is not None and "read_file" not in tools:
        assert "`read_file`" not in table_rule


@pytest.mark.parametrize("tools", [set(), {"read_file"}])
def test_large_table_without_execution_does_not_claim_full_validation(tools):
    prompt = resolve_capability_placeholders("{FILE_OPERATIONS}", tools)
    table_rule = next(line for line in prompt.splitlines() if line.startswith("- 大表计算"))

    assert "缺少程序执行能力" in table_rule
    assert "全量计算和校验尚未验证" in table_rule
    assert "不能用样例推断总体" in table_rule
    assert "`execute_code`" not in table_rule
    assert "`bash`" not in table_rule


@pytest.mark.parametrize("source", ["config", "env"])
def test_missing_image_tool_does_not_misdiagnose_configured_service(monkeypatch, source):
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(), tools=ToolsConfig())
    env = {}
    if source == "config":
        config.image_generation.endpoint = "https://example.invalid/images"
    else:
        env["BOX_AGENT_IMAGE_GENERATION_ENDPOINT"] = "https://example.invalid/images"
    prompt = build_image_generation_prompt(config, env, tools=frozenset())
    assert "未配置" not in prompt
    assert "当前会话没有内置生图工具" in prompt


@pytest.mark.parametrize("mode,file_tools,bash,sandbox", [
    ("code_agent", False, True, False),
    ("code_agent", True, False, False),
    ("data_analysis", True, False, False),
    ("general", False, False, True),
])
async def test_real_session_prompt_respects_disabled_capabilities(tmp_path, monkeypatch, mode, file_tools, bash, sandbox):
    # No turn is run: this verifies the real registration -> shared assembly path.
    config_dir = Path(__file__).resolve().parents[1] / "box_agent/config"
    config = Config(llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(enable_memory=False, workspace_dir=str(tmp_path),
                                      system_prompt_path=str(config_dir / "system_prompt.md"),
                                      code_prompt_path=str(config_dir / "code_prompt.md"),
                                      analysis_prompt_path=str(config_dir / "analysis_prompt.md")),
                    tools=ToolsConfig(enable_mcp=False, enable_skills=False,
                                      enable_file_tools=file_tools, enable_bash=bash))
    session = await AgentSession.open(config=config,
        options=SessionOptions(workspace_dir=tmp_path, session_mode=mode, sandbox_mode=sandbox),
        host=HostBindings(llm_client=object()))
    try:
        prompt = session.agent.system_prompt
        if not file_tools:
            assert "`read_email`" not in prompt
            assert "`extract_email_attachment`" not in prompt
            for instruction in ("用 `search_files` 查看", "直接调用 `search_files`", "；调用 `search_files`",
                                "文本正文用 `read_file`", "用 `write_file(path, content)`", "大文件使用 `write_file`"):
                assert instruction not in prompt
        if not bash:
            assert "使用 Bash 执行" not in prompt
            assert "**用 bash**" not in prompt
        if not sandbox:
            assert "always prefer `execute_code`" not in prompt
        assert prompt.count("## Python 计算环境") == int(sandbox)
        assert ("系统命令和 Git 操作使用 bash" in prompt) == (sandbox and bash)
    finally:
        await session.aclose()


@pytest.mark.parametrize("profile", ["acp", "cli", "python"])
@pytest.mark.parametrize("sandbox", [False, True])
async def test_utility_prompt_does_not_instruct_unregistered_tools(tmp_path, profile, sandbox):
    config_dir = Path(__file__).resolve().parents[1] / "box_agent/config"
    template_path = config_dir / "system_prompt.md"
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(enable_memory=False, workspace_dir=str(tmp_path),
                          system_prompt_path=str(template_path)),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False),
    )
    template = template_path.read_text(encoding="utf-8").replace("{SKILLS_METADATA}", "")
    session = await AgentSession.open(
        config=config,
        options=SessionOptions(profile=profile, utility=True, sandbox_mode=sandbox,
                               workspace_dir=tmp_path),
        host=HostBindings(llm_client=object(), system_prompt=template if profile == "acp" else None),
    )
    try:
        assert not session.agent.tools
        prompt = session.agent.system_prompt
        assert "`read_email`" not in prompt
        assert "`extract_email_attachment`" not in prompt
        assert "文本正文用 `read_file`" not in prompt
        assert "大文件使用 `write_file`" not in prompt
        assert "## Python 计算环境" not in prompt
        assert "使用 Bash 执行" not in prompt
        assert "`request_user_decision`" not in prompt
        assert "`sub_agent`" not in prompt
    finally:
        await session.aclose()


async def test_restricted_host_prompt_does_not_claim_configured_image_service_is_missing(tmp_path):
    config = Config(llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(enable_memory=False, workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    config.image_generation.endpoint = "https://example.invalid/images"
    session = await AgentSession.open(config=config,
        options=SessionOptions(workspace_dir=tmp_path),
        host=HostBindings(llm_client=object(), tools=[RequestUserInputTool()]))
    try:
        prompt = session.agent.system_prompt
        assert "当前会话没有内置生图工具" in prompt
        assert "未配置 `image_generation.endpoint`" not in prompt
        assert "`request_user_decision`" not in prompt
        assert "调用 `publish_artifact`" not in prompt
    finally:
        await session.aclose()


def test_excel_instructions_stay_in_the_tool_and_skill():
    tools = {"execute_code", "validate_table"}
    assert "verify_excel" not in resolve_capability_placeholders("{FILE_OPERATIONS}", tools)
    text = resolve_capability_placeholders("{FILE_OPERATIONS}", tools | {"verify_excel"})
    assert text == resolve_capability_placeholders("{FILE_OPERATIONS}", tools)



async def test_disabled_image_generation_overrides_stale_host_and_skill_guidance(tmp_path, monkeypatch):
    from box_agent.env_context import EnvContext, build_env_context_prompt
    from box_agent.prompt_capabilities import render_image_generation_policy

    monkeypatch.setenv("BOX_AGENT_IMAGE_GENERATION_ENABLED", "0")
    ctx = EnvContext.from_meta({"image_service": {"available": True}})
    assert build_env_context_prompt(ctx) == ""
    assert ctx.image_service.available
    assert "不支持模型生图" in render_image_generation_policy({"tool_search"})
    config = Config(llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(enable_memory=False, workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    config.image_generation.endpoint = "https://example.invalid/images"
    session = await AgentSession.open(config=config,
        options=SessionOptions(workspace_dir=tmp_path, profile="acp"),
        host=HostBindings(llm_client=object()))
    try:
        assert "generate_image" not in session.agent.tools
        prompt = session.agent.system_prompt
        assert "不支持模型生图" in prompt
        assert "generate_image" not in prompt
        assert "Image Generation Routing" not in prompt
    finally:
        await session.aclose()

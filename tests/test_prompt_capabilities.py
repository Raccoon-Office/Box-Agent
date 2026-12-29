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
    assert "todo_write" not in without and "补建" not in without

    prompt = resolve_capability_placeholders("{PLANNING_TOOLS}", tools | {"todo_write"})
    assert "plan_write" not in prompt and "plan_read" not in prompt
    assert prompt.count("主动使用 `todo_write` 跟踪进度") == 1
    assert "3 个及以上独立步骤的任务、用户提出的多项任务或明确的清单要求" in prompt
    assert "执行中发现任务复杂时及时补建" in prompt
    assert "开始一项工作前标记进行中，完成后立即更新，不要在最后集中补记" in prompt
    assert "最终回复前核对清单与实际进度是否一致" in prompt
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


@pytest.mark.parametrize("mode,worker,version", [
    ("off", True, 2),
    ("coexist", True, 2),
    ("hide_readonly", True, 2),
    ("hide_all_eligible", False, 2),
    ("hide_all_eligible", True, 1),
    ("hide_all_eligible", True, 2),
    ("hide_all_eligible", True, 3),
])
async def test_session_tool_guidance_matches_quickjs_schema(tmp_path, monkeypatch, mode, worker, version):
    from box_agent.tools import run_code
    from box_agent.tools.engine.engine import DefaultToolEngine

    monkeypatch.setattr(run_code, "quickjs_available", lambda: worker)
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(enable_memory=False, workspace_dir=str(tmp_path), tool_interface_version=version,
                          system_prompt_path=str(Config.get_bundled_config_dir() / "system_prompt.md")),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_file_tools=True,
                          enable_bash=True, run_code_exposure_mode=mode),
    )
    session = await AgentSession.open(
        config=config, options=SessionOptions(workspace_dir=tmp_path, sandbox_mode=False),
        host=HostBindings(llm_client=object()),
    )
    try:
        agent = session.agent
        prompt = agent.system_prompt
        engine = DefaultToolEngine(tools=agent.tools, tool_exposure=agent.mcp_tool_exposure)
        step = engine.prepare_tools()
        outer = {d.name for d in step.definitions}
        enabled = worker and mode != "off"
        hidden = enabled and mode == "hide_all_eligible"
        assert ("run_code" in outer) == enabled
        assert ("read_file" in outer) == (not enabled or mode == "coexist")
        assert ("write_file" in outer) == (not hidden)
        assert ("## 工具调用" in prompt) == hidden
        assert ("独立调用尽量同一次响应发出" in prompt) == (not hidden)
        assert "依赖前一步结果、写同一文件或复用同一 Python 内核时，等前一步完成" in prompt
        assert ("run_in_background=true" in prompt) == (not hidden)
        assert ("run_in_background: true" in prompt) == hidden
        assert ('lifetime: "runtime"' in prompt) == hidden
        assert ("lifetime=runtime" in prompt) == (not hidden)
        if hidden:
            assert prompt.count("## 工具调用") == 1
            assert prompt.index("# Role") < prompt.index("## 工具调用") < prompt.index("## Working Guidelines")
            assert "用外层 `tool_search` 发现工具" not in agent.tools["sub_agent"]._parent_system_prompt
        elif enabled:
            assert prompt.index("</workflow>") < prompt.index("## 工具选择")
        assert ("\n## 工具选择\n" in prompt) == (enabled and not hidden)
        if enabled:
            runner = next(d for d in step.definitions if d.name == "run_code")
            help_text = runner.parameters["properties"]["code"]["description"]
            assert "JavaScript (QuickJS)" in runner.description and "Top-level await" in help_text
            assert "asyncio" not in help_text and "asyncio" not in runner.description
            assert ('for (const path of ["a.md", "b.md", "c.md"])' in help_text) == hidden
            assert ("pwd && which python3" in help_text) == hidden
            assert ("python -m pytest -q" in help_text) == hidden
        assert ("单次工具调用即可获得所需结果时，直接使用对应工具" in prompt) == (enabled and not hidden)
        assert ("await tools.xxx({...})" in prompt) == hidden
        assert ("编写 JavaScript 脚本" in prompt) == hidden
        assert "编写 Python 脚本" not in prompt
        if not hidden:
            assert "主动使用 `todo_write` 跟踪进度" in prompt
            assert "直接用 `bash`" in prompt
            assert "文本正文用 `read_file`" in prompt
            assert ("call them via `call_tool`" in prompt) == (version == 2)
            return

        assert {"tool_search", "publish_artifact", "request_user_input"} <= outer
        assert {"read_file", "write_file", "search_files", "bash"} <= step.script_routes.keys()
        for name in ("todo_read", "todo_write"):
            assert name not in step.script_routes and f"tools.{name}(" not in help_text
            assert (name in outer) == (version >= 2)
        assert ("await tools.call(ref, args)" in prompt) == (version == 2)
        assert ("await tools.call(name, args)" in prompt) == (version == 3)
        assert "call them via `call_tool`" not in prompt
        assert "32 KiB" not in prompt + runner.description
        assert "added by their real tool name" not in prompt
        for phrase in ("只能在脚本中", "仅外层", "保持脚本简单", "减少模型往返", "同一脚本", "改完即测",
                       "直接传递中间结果", "禁止用 Bash", "相关短命令合并",
                       "只返回必要结果与关键状态", "外层 `tool_search`",
                       "开始一项工作前标记进行中", "拒绝后本轮不得重试或绕过", "有序分块",
                       "不要为了通过校验修改输入文件", "权限拒绝和访问限制不能靠切换绕过"):
            assert phrase in prompt
        for phrase in ("plain loops", "Promise.allSettled", "default 360s", "capped at 600s",
                       "JS execution is limited to 60s", "run_in_background: true", "native batch"):
            assert phrase in runner.description
        assert "asyncio.gather" not in help_text and "RETURNED_REF" not in help_text
        assert "Prefer direct tools" not in runner.description
        for conflict in ("asyncio", "直接用 `bash`", "用 bash 后台运行", "使用 `bash`", "直接调用工具",
                         "主动使用 `todo_write`", "文本正文用 `read_file`", "大文件使用 `write_file`",
                         "，调用 `search_files`", "先用 `search_files`", "先调用 `validate_table`",
                         "用一次 `apply_patch`", "tools.publish_artifact", "tools.tool_search",
                         "tools.request_user_input", "tools.read_file(path:"):
            assert conflict not in prompt
    finally:
        await session.aclose()


def test_hidden_prompt_requires_registered_runner_and_keeps_sandbox_separate(tmp_path):
    from box_agent.session_assembly import build_session_prompt

    config = Config(llm={"api_key": "test"}, agent={}, tools={"run_code_exposure_mode": "hide_all_eligible"})
    template = (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8")
    names = frozenset({"execute_code", "bash", "read_file", "write_file"})

    def build(tools):
        return build_session_prompt(config, template, workspace=tmp_path, session_mode="general",
                                    available_tools=tools, sandbox_mode=True)

    for missing in (None, frozenset(), names):
        assert "run_code" not in build(missing)
    prompt = build(names | {"run_code"})
    assert "await tools.xxx({...})" in prompt
    assert "启用 `run_in_background`" in prompt and "run_in_background=true" not in prompt
    assert "run_in_background=true" in build(names)
    assert "用 `write_file` 写入" not in prompt and "用 `read_file` 读回" not in prompt
    assert "git 用 `bash`" not in prompt
    assert "直接用 `execute_code`" in prompt and "tools.execute_code" not in prompt
    assert "先查看 cwd（`search_files`）" not in prompt
    assert "工具入口" in prompt and "tools.call(" not in prompt


@pytest.mark.parametrize("version", [2, 3])
async def test_hidden_prompt_follows_discovery_for_web_and_local_tools(tmp_path, version):
    from box_agent.schema import Message
    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.file import JsonlQueryTool
    from box_agent.tools.file.email_tool import ExtractEmailAttachmentTool
    from box_agent.tools.mcp_loader import MCPTool
    from box_agent.tools.run_code import RunCodeTool

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(enable_memory=False, workspace_dir=str(tmp_path), tool_interface_version=version,
                          system_prompt_path=str(Config.get_bundled_config_dir() / "system_prompt.md")),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False),
    )
    # Host-supplied runner. Only local discovery runs, without contacting an MCP server.
    tools = [
        RunCodeTool(exposure_mode="hide_all_eligible"),
        MCPTool("web_extract", "extract", {}, object(), server_name="box-agent-web-extract"),
        MCPTool("mcp__docs__lookup", "lookup", {}, object(), server_name="docs", remote_name="lookup"),
        JsonlQueryTool(str(tmp_path)), ExtractEmailAttachmentTool(str(tmp_path)),
    ]
    session = await AgentSession.open(
        config=config, options=SessionOptions(workspace_dir=tmp_path, sandbox_mode=False),
        host=HostBindings(llm_client=object(), tools=tools),
    )
    try:
        agent = session.agent
        prompt = agent.system_prompt
        key = "name" if version == 3 else "ref"
        assert f"await tools.call({key}, args)" in prompt
        if version == 2:
            assert "其余引用走外层 `call_tool`" in prompt
        assert "asyncio.gather" not in prompt
        manager = agent.mcp_tool_exposure
        engine = DefaultToolEngine(tools=agent.tools, tool_exposure=manager)
        initial = engine.prepare_tools()
        assert not initial.script_routes
        runner = next(d for d in initial.definitions if d.name == "run_code")
        assert "Prefer direct tools" not in runner.description
        # References can be available before discovery exposes named web shortcuts.
        guidance = f"independent web searches and page fetches, including those via tools.call({key}, args)"
        for description in (runner.to_schema()["description"], runner.to_openai_schema()["function"]["description"]):
            assert guidance in description
            assert "Promise.allSettled" in description
            assert "return_exceptions" not in description
        names = ["web_extract", "mcp__docs__lookup", "query_jsonl", "extract_email_attachment"]
        result = await agent.tools["tool_search"].invoke(
            {"tool_names": names}, context=ToolInvocationContext(parent_tool_call_id="lookup"),
        )
        manager.record_search_result("lookup", result.content)
        manager.acknowledge_search_results([
            Message(role="tool", name="tool_search", tool_call_id="lookup", content=result.content),
        ])
        step = engine.prepare_tools()
        assert set(names) <= step.routed_targets.keys()
        runner = next(d for d in step.definitions if d.name == "run_code")
        assert guidance in runner.description
        assert "Promise.allSettled" in runner.description
        assert "return_exceptions" not in runner.description
        assert step.script_routes["web_extract"] == "await tools.web_extract({...})"
        assert step.script_routes["query_jsonl"] == "await tools.query_jsonl({...})"
        route = step.script_routes["mcp__docs__lookup"]
        assert route == f"await tools.call({'name' if version == 3 else 'tool_ref'}, args)"
        code = runner.parameters["properties"]["code"]["description"]
        assert route in result.content
        assert runner.to_schema() == next(d for d in initial.definitions if d.name == "run_code").to_schema()
        assert all(step.script_routes[name] in result.content for name in names)
        wrapper = next(d for d in step.definitions if d.name == "call_tool")
        if version == 3:
            assert set(wrapper.parameters["properties"]) == {"name", "arguments"}
            for text in (prompt, wrapper.description, code, result.content):
                assert "tool_ref" not in text and "arguments_json" not in text
        else:
            assert set(wrapper.parameters["properties"]) == {"tool_ref", "arguments_json"}
        assert step.script_routes["extract_email_attachment"] == "await tools.extract_email_attachment({...})"
        assert prompt == agent.system_prompt
    finally:
        await session.aclose()


def test_hidden_guidance_and_examples_follow_available_tools(tmp_path):
    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.file import ReadTool
    from box_agent.tools.file_tools import EditTool
    from box_agent.tools.run_code import RunCodeTool

    prompt = resolve_capability_placeholders(
        "{TOOL_SELECTION}", {"run_code", "get_skill", "read_file"}, script_first=True,
    )
    assert "`get_skill`" in prompt and "`read_file`" in prompt
    assert all(name not in prompt for name in ("bash", "tool_search", "edit_file", "search_files"))
    tools = [RunCodeTool(exposure_mode="hide_all_eligible"), ReadTool(str(tmp_path), False),
             EditTool(str(tmp_path)), BashTool(workspace_dir=str(tmp_path))]
    engine = DefaultToolEngine(tools={tool.name: tool for tool in tools})
    for available in ({"read_file"}, {"bash"}, {"edit_file"}, {"bash", "edit_file"}, set()):
        step = engine.prepare_tools(is_tool_visible=lambda name: name == "run_code" or name in available)
        runner = next(d for d in step.definitions if d.name == "run_code")
        schema = runner.to_schema()
        function = runner.to_openai_schema()["function"]
        assert schema["description"] == function["description"]
        assert schema["input_schema"] == function["parameters"]
        help_text = function["parameters"]["properties"]["code"]["description"]
        assert ("for (const path of" in help_text) == ("read_file" in available)
        assert ("pwd && which python3" in help_text) == ("bash" in available)
        assert ("python -m pytest -q" in help_text) == ({"bash", "edit_file"} <= available)
        assert ("tools.bash" in runner.description) == ("bash" in available)
        assert "asyncio.gather" not in runner.description and "tools.call(" not in runner.description

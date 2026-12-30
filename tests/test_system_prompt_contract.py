from pathlib import Path

import pytest

from box_agent.prompt_capabilities import resolve_capability_placeholders
from box_agent.tools.request_user_decision_tool import RequestUserDecisionTool
from box_agent.tools.setup import render_system_prompt_template


def _raw_prompt() -> str:
    return Path("box_agent/config/system_prompt.md").read_text(encoding="utf-8")


def _prompt() -> str:
    return resolve_capability_placeholders(_raw_prompt(), None)


def test_system_prompt_guides_observable_background_work():
    prompt = render_system_prompt_template(_prompt())
    assert "同批的 `bash` 和 `execute_code` 默认仍按顺序执行" in prompt
    assert "run_in_background=true" in prompt
    assert "复用同一 Python 内核" in prompt
    assert "可观察进度的后台执行" in prompt
    assert "先推进独立工作" in prompt
    assert "任务完成后本轮自动继续" in prompt
    assert "避免轮询或固定 sleep" in prompt


def test_parallel_plan_distinguishes_batching_from_background_execution():
    prompt = render_system_prompt_template(_prompt())
    workflow = prompt.split("<workflow>", 1)[1].split("</workflow>", 1)[0]
    assert "独立的耗时任务一起启动" in workflow
    assert "用户要求串行" in workflow
    assert '第一项传 `"run_in_background": true`' in prompt.split('</workflow>', 1)[1]
    assert "同一响应中连续调用多个 `sub_agent`" in workflow
    assert "run_in_background" not in resolve_capability_placeholders(_raw_prompt(), {"read_file"})


def test_background_guidance_respects_available_executors():
    placeholder = "{BACKGROUND_EXECUTION}"
    assert resolve_capability_placeholders(placeholder, {"read_file"}) == ""
    python = resolve_capability_placeholders(placeholder, {"execute_code"})
    assert "`execute_code`" in python and "bash" not in python
    assert "第二项立即开始" not in python
    shell = resolve_capability_placeholders(placeholder, {"bash"})
    assert "第二项立即开始" in shell and "execute_code" not in shell


def test_system_prompt_keeps_the_stable_template_compact():
    prompt = _raw_prompt()

    assert len(prompt) <= 4_300
    assert prompt.count("{SKILLS_METADATA}") == 1
    assert prompt.count("{SANDBOX_INFO}") == 1
    assert prompt.count("{FILE_DELIVERY_INFO}") == 1
    assert prompt.count("{PLANNING_TOOLS}") == 1


def test_agent_identity_replaces_role_and_disclosure_without_changing_shared_rules():
    template = _raw_prompt()
    default = render_system_prompt_template(template)
    identity = {
        "role": "你是看山工作台，一款 AI 桌面工作平台。",
        "disclosure": "可告知用户你是「看山工作台」；不披露底层模型和内部实现。",
    }
    custom = render_system_prompt_template(template, agent_identity=identity)

    assert template.count("{AGENT_ROLE}") == 1
    assert template.count("{IDENTITY_DISCLOSURE}") == 1
    assert identity["role"] in custom
    assert identity["disclosure"] in custom
    assert "商汤小浣熊" not in custom and "商汤科技" not in custom
    assert "申小助" not in custom
    assert "你是申小助" in default and "可告知用户你是「申小助」" in default
    assert "商汤小浣熊" not in default and "商汤科技" not in default
    assert "禁止生成政治、色情、暴力、歧视、隐私泄露内容" in custom
    assert "不得在回复、日志、命令参数或交付产物中明文显示用户提供的" in custom
    assert "{AGENT_ROLE}" not in custom and "{IDENTITY_DISCLOSURE}" not in custom
    caller_prompt = "Caller-defined identity: 商汤小浣熊"
    assert render_system_prompt_template(caller_prompt, agent_identity=identity) == caller_prompt


@pytest.mark.parametrize("value", [
    None, "看山工作台", 42, {}, [], {"role": "看山工作台"},
    {"role": "", "disclosure": "public"}, {"role": "role", "disclosure": " "},
    {"role": 42, "disclosure": "public"}, {"role": "role", "disclosure": []},
    {"role": "x" * 4097, "disclosure": "public"},
    {"role": "role", "disclosure": "x" * 4097},
])
def test_invalid_optional_agent_identity_keeps_both_default_paragraphs(value):
    template = _raw_prompt()
    assert render_system_prompt_template(template, agent_identity=value) == render_system_prompt_template(template)


def test_system_prompt_refers_to_the_request_date_without_embedding_a_date():
    rendered = render_system_prompt_template(_prompt(), current_date="2026-08-26")

    assert "2026-08-26" not in rendered
    assert "最近一条由运行时提供的 `<current_date>`" in rendered
    assert "{{.CurrentDate}}" not in rendered
    assert "{{.Language}}" not in rendered


def test_system_prompt_forbids_plaintext_user_credentials():
    prompt = _prompt()

    assert "不得在回复、日志、命令参数或交付产物中明文显示用户提供的" in prompt
    assert "API Key、Access Token、Secret、密码等敏感凭据" in prompt
    assert "确需引用时仅显示脱敏片段" in prompt


def test_system_prompt_resolves_paths_without_broad_home_searches():
    prompt = _prompt()

    assert "相对路径从 cwd 解析" in prompt
    assert "任务子目录只管文件，不改 cwd" in prompt
    assert "不搜主目录" in prompt
    assert "失败再问" in prompt


def test_system_prompt_lets_the_model_choose_a_task_directory():
    prompt = resolve_capability_placeholders(_prompt(), None)

    assert "新建交付物前，先用 `search_files` 查看 cwd" in prompt
    assert "默认用 cwd" in prompt
    assert "只有较多无关文件时才建语义化任务目录" in prompt
    assert "交付物、运行依赖和需保留的中间成果及 QA 证据" in prompt
    assert "临时目录不可用时优先在内存中处理" in prompt
    assert "文件工具使用展开后的绝对路径" in prompt
    assert "cwd 空、文件少或均属本任务时直接使用 cwd" in prompt
    assert "PPT 与深度研究共用该目录" in prompt


@pytest.mark.parametrize("tools", [None, {"bash"}, {"execute_code", "read_file"}])
def test_candidate_assets_use_managed_scratch_without_closeout_deletes(tools):
    prompt = resolve_capability_placeholders(_raw_prompt(), tools)

    assert "产物、素材、中间文件、QA 均放其中" not in prompt
    assert "候选素材" in prompt and "$BOX_AGENT_SCRATCH_DIR" in prompt
    assert "由运行时回收" in prompt
    assert "选定的素材先复制到任务目录再引用" in prompt
    assert "不为整理目录主动删除文件或申请删除权限" in prompt
    assert "即使已写到工作区也保留" in prompt
    assert "调试脚本" in prompt and "校验副本" in prompt
    assert "确需删除时单独执行" in prompt
    assert "用户明确要求删除交付物或其依赖时，先说明具体影响" in prompt


def test_system_prompt_distinguishes_missing_attachments_from_explicit_paths():
    prompt = _prompt()

    assert "用户明确说明文件“还没有上传/未上传/未提供”时" in prompt
    assert "视为确定缺失，不得调用 `search_files` 或猜测路径" in prompt
    assert "直接调用它请求上传文件或提供路径" in prompt
    assert "用户已经给出路径或位置时" in prompt
    assert "才先按当前路径与权限语义调用工具验证" in prompt
    assert "不要仅因缺少附件元信息就把请求判定为缺失输入" in prompt


def test_system_prompt_keeps_workflow_policy_without_duplicating_tool_schemas():
    # Todo guidance is capability-rendered; a full session gets all of it.
    prompt = resolve_capability_placeholders(_prompt(), None)

    assert "主动使用 `todo_write` 跟踪进度" in prompt
    assert "Todo 只记录进度" in prompt
    assert "plan_write" not in prompt
    assert "不是事实证据或结论来源" in prompt
    assert "参数和状态转换以当前工具 schema 为准" in prompt
    assert "最终交付和验证由主 Agent 完成" in prompt
    assert "action=\"transition\"" not in prompt
    assert "write_scope=[" not in prompt
    assert '"max_tool_calls"' not in prompt


def test_system_prompt_requires_authoritative_current_evidence():
    prompt = _prompt()

    assert "必须按今天日期检索或核对当前权威来源" in prompt
    assert "优先使用官方公告、模型卡、开发者文档、透明度页面或权威一手来源" in prompt
    assert "不要用“公开资料不多”替代答案" in prompt
    assert "搜索链接、占位符或“请自行查看”不能冒充已取得的结果" in prompt


def test_system_prompt_separates_source_content_from_search_clues():
    prompt = _prompt()

    assert "才可声称“已读到原文/完整内容”" in prompt
    assert "搜索结果、标题、摘要、转载页或相近内容只能作为线索" in prompt
    assert "不能替代原文" in prompt
    assert "读取失败时明确说明原因和证据缺口" in prompt
    assert "不得声称已读取、打开或核对" in prompt


def test_comparisons_distinguish_observations_from_inference_and_unknown_capabilities():
    prompt = _prompt()
    assert "仅需总结时不附加评价，未测维度写未知" in prompt
    assert "对比须对齐工作范围并区分实测、推断与未知" in prompt
    assert "HTTP 200 不证明完整" in prompt
    assert "无可比实测，不断言速度、稳定性或能力高低" in prompt
    assert "封装、最终回答和图片/blob引用不证明底层实现或理解效果" in prompt
    assert "未见传图记录时，内部传图方式写未知" in prompt
    assert "耗时说明起止和工作量" in prompt
    assert "总结中的“没有/未含”等判断须核对相关材料" in prompt
    assert "区分正文与配图新增信息" in prompt
    assert "示例不等于实测，数量不证明原因" in prompt


def test_system_prompt_requires_source_readback_before_reusing_record_facts():
    prompt = _prompt()

    assert "摘要、汇总数或排除名单不能证明单条记录的状态或原因" in prompt
    assert "先用工具回读将要引用的源记录或已核验报告" in prompt
    assert "摘要和助手先前写的说明不算这次回读" in prompt
    assert "只陈述排除或分组事实，不为每条记录补状态或原因" in prompt
    assert "关键数据、状态与用户验收项须有实际产物的核验证据" in prompt
    assert "复用本轮已完成的对应检查" in prompt


def test_system_prompt_keeps_user_prohibitions_during_error_recovery():
    prompt = _prompt()

    assert "用户明确禁止安装、联网或委派时" in prompt
    assert "工具/Skill 的通用安装建议、报错或压缩恢复不构成例外" in prompt
    assert "使用已有可用能力，确实受阻则保留产物并说明缺口" in prompt


def test_system_prompt_routes_direct_sources_before_marketplace_search():
    prompt = _prompt()

    assert "先读取并核对该直接来源" in prompt
    assert "不要把直接来源请求改写为市场搜索" in prompt
    assert "单个目录、服务或 Skill 市场的空结果只代表该来源未命中" in prompt
    assert "存在其他安全可用来源时不得据此结束任务" in prompt


def test_system_prompt_continues_unspecified_skill_source_discovery():
    prompt = _prompt()

    assert "未指定来源时，不等于仅从 Skill 市场安装" in prompt
    assert "未命中或不可用时继续搜索 GitHub 等公开来源并核对仓库与 SKILL.md" in prompt
    assert "只有用户明确限定仅从市场安装时才不扩展来源" in prompt
    assert "不得绕过用户已拒绝的安装授权" in prompt


def test_system_prompt_forbids_reusing_model_history_placeholders():
    prompt = _prompt()

    assert "[Full tool-call argument omitted from model history]" in prompt
    assert "是内部历史摘要，不是真实文件内容" in prompt
    assert "绝不能复制到任何工具参数" in prompt
    assert "不要为绕过摘要保护而改用 `execute_code`" in prompt


def test_system_prompt_routes_large_jsonl_to_bounded_query_tool():
    prompt = resolve_capability_placeholders(_prompt(), None)

    assert "JSONL/NDJSON" in prompt
    assert "使用 `query_jsonl` 做字段投影和游标分页" in prompt
    assert "不要因 JSONL 超长记录改用 `execute_code` 整体读取" in prompt


def test_system_prompt_keeps_file_delivery_mode_specific():
    prompt = _prompt()

    assert "{FILE_DELIVERY_INFO}" in prompt
    assert "同名直接覆盖" not in prompt
    assert "所有交付物落 `{workspace}/output/`" not in prompt


def test_system_prompt_pauses_only_for_blocking_input_or_sensitive_decisions():
    prompt = _prompt()

    assert "确实阻塞可信交付时" in prompt
    assert "若 `request_user_input` 可用，必须调用一次" in prompt
    assert "只问一个聚焦问题并列出最少必要字段" in prompt
    assert "保留已有产物并在用户补充后继续" in prompt
    assert "**向用户提问**" in prompt
    assert "需要用户在选项中选择时使用 `request_user_decision`" in prompt
    assert "可推荐偏好，不得使用 `request_user_input`" in prompt
    decision_schema = RequestUserDecisionTool().parameters["properties"]
    assert "default_option_id" in decision_schema
    assert decision_schema["requested_auto_submit_seconds"]["default"] == 30
    assert "推荐默认项（`default_option_id`）并请求 30 秒倒计时" in prompt
    assert "若已给出 `default_option_id`，超时或自动提交时必须采用该默认项" in prompt
    assert "不得改选其他偏好" in prompt
    assert "design 改成 fast" not in prompt  # PPT-specific; the presentation-mode envelope owns it
    assert "已授权操作直接继续，不重复确认" in prompt
    assert "新增未授权的敏感事项须等待用户选择，不得自动提交" in prompt


def test_system_prompt_checks_explicit_requirements_before_completion():
    prompt = _prompt()

    assert "交付前对照用户原话和后续补充" in prompt
    assert "冲突处以最新更正为准" in prompt
    assert "已满足、未验证和明确失败" in prompt
    assert "非关键检查或增强失败时保留可用成果" in prompt
    assert "如实说明未验证项和交付缺口，不得将未完成的任务宣称为已完成" in prompt
    assert "明确标记未完成和证据缺口" in prompt


def test_verification_uses_evidence_appropriate_to_the_requested_outcome():
    workflow = _prompt().split("<workflow>", 1)[1].split("</workflow>", 1)[0]
    assert "先验证内容和功能，有视觉要求时再看实际呈现" in workflow
    assert "复用有效证据，只补查缺项" in workflow
    assert "必要的全量校验和独立审计" in workflow
    assert "待办和自选方案只辅助执行" in workflow
    assert "发现具体缺陷再修改" in workflow and "复核受影响的部分" in workflow
    assert "自选方案失败可舍弃" in workflow and "先核对检查方法" in workflow
    assert "最多修补" not in workflow


def test_verification_reuses_current_output_checks_and_resolves_real_differences():
    workflow = _prompt().split("<workflow>", 1)[1].split("</workflow>", 1)[0]
    assert "生成时对成品做过的检查也算在内" in workflow
    assert "按用户要求和原始数据定位首个差异" in workflow
    assert "证据已覆盖要求就交付" in workflow
    assert "不为再次确认而重读文件、重跑测试或另写验证脚本" in workflow


def test_runtime_confirmation_is_explicit_and_not_duplicated_in_image_guidance():
    from types import SimpleNamespace
    from box_agent.tools.setup import build_image_generation_prompt
    from box_agent.tools.bash_tool import BashTool

    for tools in (None, {"bash", "request_user_decision"}, {"generate_image", "request_user_decision"}, {"bash"}):
        prompt = resolve_capability_placeholders(_raw_prompt(), tools)
        assert prompt.count("命令执行及图片生成/编辑：") == 1
        assert "含用户明确要求继续" in prompt
        assert "不要用决策卡或普通文字重复询问授权" in prompt
        assert "必要的内容、对象和范围仍可澄清" in prompt
        assert "拒绝后本轮不得重试或绕过" in prompt
    assert "命令执行及图片生成/编辑：" not in resolve_capability_placeholders(_raw_prompt(), set())
    assert "request_user_decision" not in build_image_generation_prompt(SimpleNamespace(image_generation=None), {})
    assert "explicit request to continue" in BashTool().description
    assert "runtime handles permission and dangerous-command confirmation" in BashTool().description

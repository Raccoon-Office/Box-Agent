"""The code_agent method is a bundled Skill, not a separate mode prompt."""
import json
from pathlib import Path

from box_agent.project_context import (
    PROJECT_WORKSPACE_MODE_PROMPT,
    build_project_workspace_mode_prompt,
    code_engineering_skill_body,
)
from box_agent.prompt_capabilities import render_skill_routing, resolve_capability_placeholders
from box_agent.tools.skill_loader import SkillLoader

SKILLS_DIR = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
SKILL_PATH = SKILLS_DIR / "code-engineering" / "SKILL.md"


def test_engineering_skill_carries_the_former_code_mode_contract():
    body = SKILL_PATH.read_text(encoding="utf-8")
    for phrase in (
        "只知文件名或扩展名时用 `glob`", "查找符号或内容时用 `grep`", "回退到 `search_files`",
        "用 `bash` 按当前 shell 语法运行只读、非递归的目录命令", '`glob("*")`', '`pattern="*"` 代替目录列表',
        "不要默认创建或使用 `output/`", "Project Startup Context", "搜索结果截断或超时只能作为线索",
        "改动保持小而可回退", "编辑已有文件前先读",
        "`git diff`/`git status` 失败不能当作已确认", "JS 引用的 id/selector 与 HTML 一致",
        "未提交的改动", "不 commit、push", "`reset --hard`", "`--force`/`--no-verify`",
        "只提交本次改动涉及的文件", "`.env`", "`file_path:line_number`",
        "无法确认精确行号时明确说明，不得猜测", "改了哪些文件、跑过哪些检查",
    ):
        assert phrase in body, phrase
    assert "Get-ChildItem" not in body


def test_engineering_skill_is_a_discoverable_builtin():
    manifest = json.loads((SKILLS_DIR / "_manifest.json").read_text(encoding="utf-8"))
    assert {"name": "code-engineering", "path": "code-engineering/SKILL.md"} in manifest["skills"]
    loader = SkillLoader(skills_dir=str(SKILLS_DIR))
    loader.discover_skills()
    skill = loader.get_skill("code-engineering")
    assert skill is not None and not skill.broken
    assert "软件工程" in skill.description


def test_prompt_routes_code_work_to_the_skill_only_when_it_can_be_loaded():
    assert 'get_skill("code-engineering")' in render_skill_routing(None)
    assert 'get_skill("code-engineering")' in render_skill_routing({"get_skill"})
    assert render_skill_routing({"read_file", "bash"}) == ""
    assert resolve_capability_placeholders("x{SKILL_ROUTING}y", set()) == "xy"


def test_sessions_without_get_skill_inline_the_engineering_method():
    body = code_engineering_skill_body()
    assert body.startswith("# 软件工程任务规范")
    assert "---" not in body.splitlines()[0]
    for tools in (None, {"get_skill", "bash"}):
        pointer = build_project_workspace_mode_prompt(tools)
        assert pointer.startswith(PROJECT_WORKSPACE_MODE_PROMPT)
        assert 'get_skill("code-engineering")' in pointer and body not in pointer
    inlined = build_project_workspace_mode_prompt({"bash", "read_file"})
    assert inlined.startswith(PROJECT_WORKSPACE_MODE_PROMPT)
    assert body in inlined


def test_engineering_skill_requires_type_boundary_tests_before_coercion():
    body = SKILL_PATH.read_text(encoding="utf-8")
    assert "转换前" in body and "类型不同" in body and "布尔" in body


def test_engineering_skill_distinguishes_equal_totals_from_equal_inputs():
    body = code_engineering_skill_body()
    assert "原始条件" in body and "空集合" in body and "合计为零" in body


def test_engineering_skill_derives_branch_expectations_independently_of_the_implementation():
    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    for body in (loader.get_skill("code-engineering").content, code_engineering_skill_body()):
        assert body.index("按需求") < body.index("## 修改")
        assert "未命中特例" in body and "普通规则" in body
        assert "区分" in body and "预期相同" in body
        assert "实际输出" in body and "改预期" in body

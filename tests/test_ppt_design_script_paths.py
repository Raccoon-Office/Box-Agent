"""Run documented Skill entrypoints from a separate project directory."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("presentation-design")


REPO = Path(__file__).resolve().parents[1]
DESIGN = REPO / "box_agent/skills/presentation-design"


@pytest.fixture(params=["builtin", "portable"])
def installed_skills(request, tmp_path):
    source = json.loads((DESIGN / "source.json").read_text(encoding="utf-8"))
    aliases = {name: name for name in source["skill_names"].values()}
    if request.param == "portable":
        suffix = source["version"].replace(".", "")
        aliases = {name: original.replace("068", suffix)
                   for original, name in source["skill_names"].items()}
    root = tmp_path / "技能 安装's & root" / ("modules" if request.param == "portable" else "skills")
    for name, alias in aliases.items():
        destination = root / alias
        shutil.copytree(DESIGN / "skills" / name, destination,
                        ignore=shutil.ignore_patterns("node_modules", "__pycache__", "tests", "fonts"))
        if request.param == "portable":
            for file in destination.rglob("*"):
                if file.is_file() and file.suffix in {".md", ".py", ".txt", ".json"}:
                    text = file.read_text(encoding="utf-8")
                    for standard, portable in aliases.items():
                        text = text.replace(standard, portable)
                    file.write_text(text, encoding="utf-8")
    return {name: root / alias for name, alias in aliases.items()}


def test_documented_entrypoints_resolve_outside_the_project(installed_skills, tmp_path):
    project = tmp_path / "项目 & output"
    project.mkdir()
    traps = project / "scripts"
    traps.mkdir()
    script_names = {"dsl.py", "check_numbers.py", "review_image.py", "web_search.py", "image_search.py", "fetch_image.py",
                    "image_generate.py", "parse_user_docs.py", "pdf_figures.py", "xml_lint.py",
                    "check_environment.py", "iconpark_tool.py", "gen_svg_charts.py"}
    for name in script_names:
        (traps / name).write_text("raise SystemExit('project script must not run')", encoding="utf-8")
    roots = {
        "SKILL_ROOT": installed_skills["sn-ppt-dsl"],
        "STORY_SKILL_ROOT": installed_skills["sn-ppt-design-story"],
        "ENTRY_SKILL_ROOT": installed_skills["sn-ppt-design-entry"],
        "TOOLS_SKILL_ROOT": installed_skills["sn-ppt-design-tools"],
        "DOCTOR_SKILL_ROOT": installed_skills["sn-ppt-design-doctor"],
    }
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
           "SN_PPT_ENV_FILE": str(project / "no-provider.env")}
    env.pop("PYTHONPATH", None)
    scripts = set()
    for name in installed_skills:
        document = installed_skills[name] / "SKILL.md"
        documents = [document]
        if name == "sn-ppt-dsl":
            documents += [installed_skills[name] / "references/design.md",
                          installed_skills[name] / "vendor/doubao/references/xml/iconpark.md",
                          installed_skills[name] / "vendor/doubao/references/workflow/validation-xml.md"]
        for document in documents:
            text = document.read_text(encoding="utf-8")
            for variable, relative in re.findall(
                    r'python3? "<([A-Z_]+)>/([^"\n]+\.py)"', text):
                script = roots[variable] / relative
                assert script.is_file(), (document, script)
                assert not script.is_relative_to(project)
                scripts.add(script)
    assert {script.name for script in scripts} == script_names
    for script in sorted(scripts):
        result = subprocess.run([sys.executable, str(script), "--help"], cwd=project,
                                env=env, capture_output=True, timeout=30)
        assert result.returncode == 0, (script, result.stdout, result.stderr)
    assert sorted(p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file()) == [
        "scripts/" + name for name in sorted(p.name for p in traps.iterdir())]


def test_documented_svg_import_uses_the_skill_directory(installed_skills, tmp_path):
    project = tmp_path / "independent-project"
    project.mkdir()
    document = (installed_skills["sn-ppt-dsl"]
                / "vendor/doubao/references/xml/xml-schema-quick-ref.md")
    text = document.read_text(encoding="utf-8")
    snippet = re.search(r'python -c "([^"]*from gen_svg_charts import chart_help[^"\n]*)"', text)
    assert snippet is not None
    scripts = installed_skills["sn-ppt-dsl"] / "vendor/doubao/scripts"
    result = subprocess.run([sys.executable, "-B", "-c", snippet.group(1), str(scripts)],
                            cwd=project, capture_output=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert b"sankey" in result.stdout.lower()

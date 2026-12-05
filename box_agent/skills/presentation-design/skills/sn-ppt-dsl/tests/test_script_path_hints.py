"""Follow script help and diagnostics from an unrelated project directory."""

import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def installed_vendor(tmp_path):
    vendor = tmp_path / "技能 含空格 & 本地" / "vendor" / "doubao"
    shutil.copytree(ROOT / "vendor" / "doubao", vendor,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    project = tmp_path / "独立项目"
    project.mkdir()
    return vendor, project


def run(project, script, *arguments):
    return subprocess.run([sys.executable, str(script), *map(str, arguments)],
                          cwd=project, env={**os.environ, "PYTHONUTF8": "1"},
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("path", [r"C:\Skills&A\scripts\iconpark_tool.py",
                                 r"C:\Skill root\scripts\iconpark_tool.py"])
def test_windows_recovery_command_quotes_the_script_even_without_spaces(path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.syspath_prepend(str(ROOT / "vendor/doubao/scripts"))
        namespace = runpy.run_path(str(ROOT / "vendor/doubao/scripts/xml_lint.py"))
        patch.setattr(sys, "platform", "win32")
        command = namespace["_python_command"](SimpleNamespace(resolve=lambda: path))
    assert command == f'python "{path}"'


def test_invalid_icon_hint_leads_to_the_installed_search_script(installed_vendor):
    vendor, project = installed_vendor
    source = project / "page.xml"
    source.write_text('''<slide xmlns="https://www.larkoffice.com/sml/2.0"><data>
<icon iconType="not-an-icon" topLeftX="48" topLeftY="80" width="40" height="40">
<fill><fillColor color="rgb(30,80,100)"/></fill></icon>
</data></slide>''', encoding="utf-8")
    failed = run(project, vendor / "scripts/xml_lint.py", "--input", source)
    assert failed.returncode == 1, failed.stderr
    report = json.loads(failed.stdout)
    issues = report["document"]["errors"] + [issue for page in report["slides"] for issue in page["errors"]]
    hint = next(issue["hint"] for issue in issues if issue["code"] == "iconpark_unsupported_icon_type")
    quoted_path = re.search(r'''["']([^"']*iconpark_tool\.py)["']''', hint)
    assert quoted_path, hint
    script = Path(quoted_path.group(1))
    assert script.is_absolute() and script == (vendor / "scripts/iconpark_tool.py").resolve()
    result = run(project, script, "search", "--query", "趋势", "--limit", 2)
    assert result.returncode == 0, result.stderr
    matches = json.loads(result.stdout)
    assert matches and all(item["iconType"].startswith("iconpark/") for item in matches)
    assert not (project / "scripts").exists()


@pytest.mark.parametrize("filename", ["iconpark_tool.py", "xml_lint.py", "gen_svg_charts.py"])
def test_help_identifies_its_installed_absolute_script(installed_vendor, filename):
    vendor, project = installed_vendor
    script = vendor / "scripts" / filename
    result = run(project, script, "--help")
    assert result.returncode == 0, result.stderr
    assert str(script.resolve()) in result.stdout + result.stderr
    assert not (project / filename).exists()


@pytest.mark.parametrize("name", [None, "sankey"])
def test_chart_help_import_setup_works_from_an_unrelated_project(installed_vendor, name):
    vendor, project = installed_vendor
    scripts = vendor / "scripts"
    get_help = (f"import sys; sys.path.insert(0, {str(scripts)!r}); "
                f"from gen_svg_charts import chart_help; print(chart_help({name!r}))")
    result = run(project, "-c", get_help)
    assert result.returncode == 0, result.stderr
    assert str((vendor / "references/style").resolve()) in result.stdout
    setup = re.search(r"```python\n(.*?)\n```", result.stdout, re.S).group(1)
    # Execute the exact import instructions returned to the author, not a
    # test-only import path. Then use an exported chart to produce real SVG.
    program = (setup + "\nsvg = make_sankey(left_nodes=['A'], right_nodes=['B'], "
               "flows=[('A', 'B', 10)])\nassert '<svg' in svg\nprint('svg ready')")
    imported = run(project, "-c", program)
    assert imported.returncode == 0, imported.stderr
    assert imported.stdout.strip() == "svg ready"
    assert not (project / "scripts").exists()

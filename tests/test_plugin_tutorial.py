"""Exercise the marketplace tutorial without touching installed skills or plugins."""
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest

from box_agent.plugins.management import manage
from box_agent.plugins.standard_package import inspect_standard_plugin
from box_agent.tools.skill_loader import SkillLoader
from scripts.generate_skills_manifest import BUILTIN_SKILL_NAMES, SKILLS_DIR


TUTORIAL = SKILLS_DIR / "raccoon-plugin-dev"
pytestmark = pytest.mark.skipif(
    TUTORIAL.name not in BUILTIN_SKILL_NAMES,
    reason="This distribution does not ship the raccoon-plugin-dev tutorial",
)


def run_script(script, *args, check=True):
    return subprocess.run(
        [sys.executable, str(TUTORIAL / "scripts" / script), *args],
        capture_output=True, timeout=25, check=check,
        env={**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]},
    )


@pytest.mark.parametrize("example", ["actions", "stats", "chart"])
def test_generated_zip_installs_with_expected_entries(tmp_path, example):
    project = tmp_path / "我的 插件" / f"my-{example}"
    created = run_script("create_plugin.py", example, project, "--zip")
    skill = project / "skills" / project.name / "SKILL.md"
    assert str(skill.resolve()) in created.stdout.decode(sys.stdout.encoding)
    target = tmp_path / "unpacked" / project.name
    with ZipFile(project.with_suffix(".zip")) as archive:
        assert set(archive.namelist()) == {
            path.relative_to(project.parent).as_posix() for path in project.rglob("*") if path.is_file()
        }
        archive.extractall(target.parent)
    plan = inspect_standard_plugin(target)
    assert "warnings" not in plan
    assert plan["id"] == project.name
    assert [skill["name"] for skill in plan["skills"]] == [project.name]
    assert plan["slots"][0]["skill"] == project.name
    assert list(plan["mcpServers"]) == ([project.name] if example == "chart" else [])
    home = tmp_path / "profile"
    options = {"folder": str(target.resolve()), "source": "extension", "activate": True,
               "searchPath": str(Path(sys.executable).parent)}
    preview = manage(home, {"action": "preview", **options})
    assert not preview["report"]["blocked"] and not preview["report"]["missing"]
    row = manage(home, {"action": "install", **options, "ticket": preview["ticket"],
                        "choice": "install", "confirmed": True})
    assert row["enabled"] and row["id"] == project.name
    assert bool(row.get("header")) == (example == "stats")
    if example == "stats":
        run_script("check_header.py", target)
    if example == "chart":
        run_script("check_chart.py", target)


def test_example_commands_resolve_from_selected_skill(tmp_path):
    loader = SkillLoader(sources=[(TUTORIAL, "user")], skill_settings_path=tmp_path / "settings.json")
    [skill] = loader.discover_skills()
    for script in ("create_plugin.py", "check_chart.py", "check_header.py"):
        assert str(TUTORIAL / "scripts" / script) in skill.content


def test_creator_protects_existing_files_and_rejects_invalid_skill_names(tmp_path):
    for name in ("my.task", "two--words", "aux", "a" * 65):
        assert run_script("create_plugin.py", "actions", tmp_path / name, check=False).returncode
        assert not (tmp_path / name).exists()
    project = tmp_path / "work"
    project.mkdir()
    original = project / "plugin.json"
    original.write_text("original", encoding="utf-8")
    assert run_script("create_plugin.py", "actions", project, check=False).returncode
    assert original.read_text(encoding="utf-8") == "original"


@pytest.mark.parametrize("field, value", [
    ("title", "字" * 81), ("content", "😀" * 257), ("width", 400),
    ("locales", {"zh": {"title": "中文"}}), ("icon", "Unknown"),
])
def test_header_checks_what_package_discovery_does_not(tmp_path, field, value):
    root = tmp_path / "metrics"
    run_script("create_plugin.py", "stats", root)
    path = root / "plugin.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["extensions"]["com.raccoon"]["conversationHeader"][field] = value
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert "warnings" not in inspect_standard_plugin(root)
    assert run_script("check_header.py", root, check=False).returncode


def test_missing_chart_tool_fails_real_probe_even_if_inspection_passes(tmp_path):
    root = tmp_path / "chart"
    run_script("create_plugin.py", "chart", root)
    path = root / "plugin.json"
    path.write_text(path.read_text(encoding="utf-8").replace("show_bar_chart", "missing"), encoding="utf-8")
    assert "warnings" not in inspect_standard_plugin(root)
    assert run_script("check_chart.py", root, check=False).returncode


def test_chart_preserves_text_rejects_bad_values_and_serves_next_call(tmp_path):
    root = tmp_path / "chart"
    run_script("create_plugin.py", "chart", root)
    definition = inspect_standard_plugin(root)["mcpServers"]["chart"]
    command = [sys.executable, *(arg.replace("${PLUGIN_ROOT}", str(root)) for arg in definition["args"])]
    inputs = [[], [{"label": "A", "value": -1}], [{"label": "B", "value": True}],
              [{"label": "C", "value": 1}] * 13, [{"label": "<i>零</i>", "value": 0}],
              [{"label": "周一", "value": 0.1}, {"label": "周二", "value": 0.2}]]
    lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                         "params": {"name": "show_bar_chart", "arguments": {"title": "订单", "items": items}}})
             for i, items in enumerate(inputs)]
    result = subprocess.run(command, input="\n".join(lines).encode(), capture_output=True, timeout=8, check=True)
    results = [json.loads(line)["result"] for line in result.stdout.splitlines()]
    assert [bool(row.get("isError")) for row in results] == [True, True, True, True, False, False]
    assert results[4]["structuredContent"]["items"] == inputs[4]
    assert results[5]["content"][0]["text"].endswith("0.3")


def test_repack_uses_final_files_only_and_chart_accepts_custom_input(tmp_path):
    root = tmp_path / "visits"
    run_script("create_plugin.py", "chart", root)
    config = root / "plugin.json"
    config.write_text(config.read_text(encoding="utf-8").replace("随手画图", "到访对比"), encoding="utf-8")
    (root / ".env").write_text("not for sharing", encoding="utf-8")
    archive = tmp_path / "visits-v2.zip"
    run_script("create_plugin.py", "chart", root, "--pack", archive)
    with ZipFile(archive) as package:
        assert len(package.namelist()) == 5 and "visits/.env" not in package.namelist()
        assert package.read("visits/plugin.json") == config.read_bytes()
    assert run_script("create_plugin.py", "chart", root, "--pack", archive, check=False).returncode
    sample = tmp_path / "example.json"
    sample.write_text(json.dumps({"title": "到访对比", "items": [{"label": "周三", "value": 20}]}))
    run_script("check_chart.py", root, "--input", sample)
    sample.write_text(json.dumps({"title": "到访对比", "items": []}))
    assert run_script("check_chart.py", root, "--input", sample, check=False).returncode

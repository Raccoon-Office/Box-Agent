"""Exercise the marketplace tutorial without touching installed skills or plugins."""
from itertools import combinations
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
from scripts.generate_skills_manifest import SKILLS_DIR


TUTORIAL = SKILLS_DIR / "raccoon-plugin-dev"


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
    product = json.loads((target / "plugin.json").read_text(encoding="utf-8"))["extensions"]["com.raccoon"]
    assert set(product) == {"displayName", "ui"}
    expected = {"actions": ["menu"], "stats": ["toolbar", "header"],
                "chart": [["menu", "toolbar"], "header", "panel"]}
    assert [r["placement"] for r in product["ui"]["entries"]] == expected[example]
    run_script("check_entries.py", target)
    assert list(plan["mcpServers"]) == ([project.name] if example == "chart" else [])
    home = tmp_path / "profile"
    options = {"folder": str(target.resolve()), "source": "extension", "activate": True,
               "searchPath": str(Path(sys.executable).parent)}
    preview = manage(home, {"action": "preview", **options})
    assert not preview["report"]["blocked"] and not preview["report"]["missing"]
    row = manage(home, {"action": "install", **options, "ticket": preview["ticket"],
                        "choice": "install", "confirmed": True})
    assert row["enabled"] and row["id"] == project.name
    assert bool(row.get("header")) == (example in ("stats", "chart"))
    if example in ("stats", "chart"):
        assert "en" in row["header"]["locales"]
        run_script("check_header.py", target)
    if example == "chart":
        run_script("check_chart.py", target)


def test_example_commands_resolve_from_selected_skill(tmp_path):
    loader = SkillLoader(sources=[(TUTORIAL, "user")], skill_settings_path=tmp_path / "settings.json")
    [skill] = loader.discover_skills()
    for script in ("create_plugin.py", "check_chart.py", "check_header.py", "check_entries.py"):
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
    rows = manifest["extensions"]["com.raccoon"]["ui"]["entries"]
    header = next(row for row in rows if row["placement"] == "header")
    header[field] = value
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


POSITIONS = ("menu", "toolbar", "header", "panel")


@pytest.mark.parametrize("places", [c for n in range(1, 5) for c in combinations(POSITIONS, n)])
def test_all_nonempty_combinations_produce_only_selected_bindings(tmp_path, places):
    root = tmp_path / "four"
    run_script("create_plugin.py", "chart", root, "--placements", *places, "--zip")
    with ZipFile(root.with_suffix(".zip")) as archive:
        archive.extractall(tmp_path / "unpacked")
    installed = tmp_path / "unpacked" / "four"
    run_script("check_entries.py", installed)
    product = json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["extensions"]["com.raccoon"]
    rows = product["ui"]["entries"]
    actual = [where for row in rows for where in (
        row["placement"] if isinstance(row["placement"], list) else [row["placement"]])]
    assert tuple(actual) == places
    plan = inspect_standard_plugin(installed)
    assert "warnings" not in plan
    assert [s["type"] for s in plan.get("slots", [])] == (
        (["composer_toggle"] if set(places) & {"menu", "toolbar"} else [])
        + (["aux_pane"] if "panel" in places else []))
    if "header" in places:
        run_script("check_header.py", installed)
    if "panel" in places:
        run_script("check_chart.py", installed)


@pytest.mark.parametrize("places", [("menu", "menu"), ("header", "header"), ("panel",), ("above",)])
def test_creator_rejects_incompatible_placements_before_writing(tmp_path, places):
    root = tmp_path / "work"
    result = run_script("create_plugin.py", "actions", root, "--placements", *places, "--zip", check=False)
    assert result.returncode and not root.exists() and not root.with_suffix(".zip").exists()


def test_entry_checker_rejects_broken_links_and_settings_before_running_the_server(tmp_path):
    root = tmp_path / "sales"
    run_script("create_plugin.py", "chart", root)
    path = root / "plugin.json"
    original = path.read_text(encoding="utf-8")
    for patch in (
        {"placement": ["toolbar", "toolbar"]}, {"order": 1001}, {"skill": "missing"},
        {"placement": ["header", "menu"]}, {"dialog": {"type": "variants", "tool": "other"}},
        {"dialog": {"type": "form", "fields": [{"key": "x", "type": "switch", "label": "X", "default": 0}]}},
        {"dialog": {"type": "form", "fields": [{"key": "x", "type": "number", "label": "X",
                                                "min": 1, "max": 5, "default": 6}]}},
        {"run": "unknown"},
    ):
        manifest = json.loads(original)
        manifest["extensions"]["com.raccoon"]["ui"]["entries"][0].update(patch)
        path.write_text(json.dumps(manifest), encoding="utf-8")
        assert run_script("check_entries.py", root, check=False).returncode


def test_variant_checker_validates_settings_even_with_a_matching_panel(tmp_path):
    root = tmp_path / "sales"
    run_script("create_plugin.py", "chart", root)
    path = root / "plugin.json"
    manifest = json.loads(path.read_text())
    rows = manifest["extensions"]["com.raccoon"]["ui"]["entries"]
    tool = next(r["tool"] for r in rows if r["placement"] == "panel")
    dialog = {"type": "variants", "tool": tool}
    rows[0]["dialog"] = dialog

    def valid():
        path.write_text(json.dumps(manifest))
        return run_script("check_entries.py", root, check=False).returncode == 0

    assert not valid()
    dialog.update(modes=["styles"], counts=[2], formats=["text"],
                  styles=[{"value": v, "label": v} for v in ("a", "b")],
                  defaults=dict(mode="styles", count=2, format="text", sharedStyle="a",
                                seconds=30, limit=0, blind=True))
    assert valid()
    dialog["defaults"]["count"] = 3
    assert not valid()


def test_old_header_and_chart_examples_still_have_functional_checks(tmp_path):
    root = tmp_path / "old-chart"
    run_script("create_plugin.py", "chart", root)
    path = root / "plugin.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["extensions"]["com.raccoon"] = {
        "conversationHeader": {"title": "Legacy", "content": "Old guide"},
        "slots": [{"type": "aux_pane", "title": "Chart", "tool": "show_bar_chart"}],
    }
    path.write_text(json.dumps(manifest), encoding="utf-8")
    run_script("check_header.py", root)
    run_script("check_chart.py", root)

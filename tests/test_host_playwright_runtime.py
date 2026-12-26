"""Hosted presentation renderers must not select legacy workspace Playwright copies."""

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from box_agent.tools.runtime import SkillRuntimeContext
from box_agent.tools.skill_execution_env import build_skill_execution_env

from tests.skill_bundles import requires_bundle

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "box_agent/skills/document-skills/pptx/scripts"
STANDARD = ROOT / "box_agent/skills/presentation-suite/skills/sn-ppt-standard/scripts"
NODE = shutil.which("node")
SUITE = requires_bundle("presentation-suite")


def run_node(code, cwd, env):
    if NODE is None:
        pytest.skip("Node is required")
    return subprocess.run(
        [NODE, "--input-type=module", "-e", code], cwd=cwd,
        env={**os.environ, **env}, capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize("renderer", ["controlled", pytest.param("standard", marks=SUITE)])
@pytest.mark.parametrize("missing", [False, True])
def test_host_sdk_overrides_old_workspace_sdk(tmp_path, renderer, missing):
    old = tmp_path / "node_modules/playwright/index.js"
    old.parent.mkdir(parents=True)
    old.write_text("throw new Error('stale SDK was loaded');")
    host = tmp_path / "host bundle/node_modules/playwright/index.js"
    host.parent.mkdir(parents=True)
    if not missing:
        host.write_text("module.exports={chromium:{source:'host'}};")
    workspace = tmp_path / "mnt/task"
    workspace.mkdir(parents=True)
    # Copy the real loader beside the stale ancestor package to exercise Node resolution.
    source = SCRIPTS / "playwright_host.js" if renderer == "controlled" else STANDARD / "export_pptx/lib/browser_picker.mjs"
    loader = workspace / source.name
    shutil.copyfile(source, loader)
    expression = "loader.loadPlaywright().chromium.source" if renderer == "controlled" else "loader.chromium.source"
    result = run_node(
        f"import * as loader from {json.dumps(loader.as_uri())}; console.log({expression});",
        workspace,
        {"BOX_AGENT_PLAYWRIGHT_MODULE_PATH": str(host), "NODE_PATH": str(old.parent.parent)},
    )
    if missing:
        assert result.returncode != 0
        assert str(host) in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "host"
    assert "stale SDK was loaded" not in result.stderr


@pytest.mark.parametrize("renderer", [
    "controlled", pytest.param("standard", marks=SUITE), pytest.param("python", marks=SUITE),
])
@pytest.mark.parametrize("missing", [False, True])
def test_host_browser_is_authoritative(tmp_path, monkeypatch, renderer, missing):
    host_browser = tmp_path / "host browser"
    if not missing:
        host_browser.touch()
        host_browser.chmod(0o755)
    env = {"BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": str(host_browser)}
    if renderer == "python":
        monkeypatch.syspath_prepend(str(STANDARD))
        monkeypatch.setenv("BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", str(host_browser))
        namespace = runpy.run_path(str(STANDARD / "render.py"))
        if missing:
            with pytest.raises(namespace["BrowserUnavailable"]):
                namespace["_ensure_browser_available"](SimpleNamespace())
        else:
            assert namespace["_ensure_browser_available"](SimpleNamespace()) == str(host_browser)
        return
    if renderer == "controlled":
        loader = SCRIPTS / "playwright_host.js"
        expression = "loader.chromiumLaunchOptions({}).options.executablePath"
    else:
        loader = STANDARD / "export_pptx/lib/browser_picker.mjs"
        sdk = tmp_path / "sdk.js"
        sdk.write_text("module.exports={chromium:{}};")
        env["BOX_AGENT_PLAYWRIGHT_MODULE_PATH"] = str(sdk)
        expression = "loader.pickBrowserExe()"
    result = run_node(
        f"import * as loader from {json.dumps(loader.as_uri())}; console.log({expression});",
        tmp_path, env,
    )
    if missing:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(host_browser)


@pytest.mark.parametrize("platform,entry,separator", [
    ("darwin", "/Applications/Host App/browser-tools/node_modules/playwright/index.js", ":"),
    ("win32", r"C:\Host App\browser-tools\node_modules\playwright\index.js", ";"),
    ("linux", "/opt/host/browser-tools/node_modules/playwright/index.js", ":"),
])
def test_skill_subprocess_keeps_host_sdk_first(tmp_path, platform, entry, separator):
    env = build_skill_execution_env(
        SkillRuntimeContext(runtimes={}),
        base_env={"BOX_AGENT_PLAYWRIGHT_MODULE_PATH": entry},
        platform_name=platform, home_dir=tmp_path,
    )
    assert env["BOX_AGENT_PLAYWRIGHT_MODULE_PATH"] == entry
    assert env["NODE_PATH"].split(separator)[0].endswith("node_modules")
    if platform == "linux":
        assert env["NODE_PATH"].startswith("/opt/host/")
    else:
        assert "Host App" in env["NODE_PATH"].split(separator)[0]


def _managed_sdk(root: Path, platform: str) -> Path:
    modules = root / "node_modules" if platform == "win32" else root / "lib" / "node_modules"
    entry = modules / "playwright" / "index.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("module.exports={chromium:{source:'managed'}};")
    return entry


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_standalone_skill_env_uses_managed_sdk(tmp_path, platform):
    """CLI/SDK sessions have no host SDK: use the one install-browser put in skill-tools."""
    entry = _managed_sdk(tmp_path / ".box-agent" / "skill-tools", platform)
    env = build_skill_execution_env(
        SkillRuntimeContext(runtimes={}), base_env={}, platform_name=platform, home_dir=tmp_path,
    )
    assert env["BOX_AGENT_PLAYWRIGHT_MODULE_PATH"] == str(entry)
    separator = ";" if platform == "win32" else ":"
    assert env["NODE_PATH"].split(separator)[0] == str(entry.parent.parent)


def test_host_sdk_still_wins_over_managed_sdk(tmp_path):
    _managed_sdk(tmp_path / ".box-agent" / "skill-tools", "linux")
    host = "/opt/host/browser-tools/node_modules/playwright/index.js"
    env = build_skill_execution_env(
        SkillRuntimeContext(runtimes={}),
        base_env={"BOX_AGENT_PLAYWRIGHT_MODULE_PATH": host},
        platform_name="linux", home_dir=tmp_path,
    )
    assert env["BOX_AGENT_PLAYWRIGHT_MODULE_PATH"] == host


def test_no_sdk_leaves_module_path_unset(tmp_path):
    env = build_skill_execution_env(
        SkillRuntimeContext(runtimes={}), base_env={}, platform_name="linux", home_dir=tmp_path,
    )
    assert "BOX_AGENT_PLAYWRIGHT_MODULE_PATH" not in env


@pytest.mark.parametrize("entry,expected", [("cli", "cli"), ("acp", None), ("python", None), (None, None)])
def test_only_cli_entry_is_exported_to_skills(tmp_path, entry, expected):
    env = build_skill_execution_env(
        SkillRuntimeContext(runtimes={}), base_env={"BOX_AGENT_SKILL_ENTRY": "cli"},
        platform_name="linux", home_dir=tmp_path, entry=entry,
    )
    assert env.get("BOX_AGENT_SKILL_ENTRY") == expected


def _run_export_script(tmp_path, script, entry, *, sdk=True):
    if NODE is None:
        pytest.skip("Node is required")
    html = tmp_path / "index.html"
    html.write_text("<html><body><div class='slide'></div></body></html>")
    args = {
        "html_to_editable_pptx.js": [str(html), str(tmp_path / "out.pptx")],
        "html_self_check.js": [str(html)],
        "check_html_export_env.js": [],
    }[script]
    env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "browsers")}
    for name in ("BOX_AGENT_SKILL_ENTRY", "BOX_AGENT_PLAYWRIGHT_MODULE_PATH", "NODE_PATH"):
        env.pop(name, None)
    if sdk:
        env["BOX_AGENT_PLAYWRIGHT_MODULE_PATH"] = str(tmp_path / "missing/playwright/index.js")
    if entry is not None:
        env["BOX_AGENT_SKILL_ENTRY"] = entry
    result = subprocess.run(
        [NODE, str(SCRIPTS / script), *args], cwd=tmp_path, capture_output=True, text=True,
        env=env, check=False,
    )
    assert result.returncode != 0
    return result.stdout + result.stderr


SCRIPTS_WITH_BROWSER_HINT = ["html_to_editable_pptx.js", "html_self_check.js", "check_html_export_env.js"]


@pytest.mark.parametrize("script", SCRIPTS_WITH_BROWSER_HINT)
@pytest.mark.parametrize("sdk", [True, False])
def test_cli_blocked_export_is_reported_not_asked(tmp_path, script, sdk):
    """CLI has nobody to answer a choice card: report the repair step instead."""
    output = _run_export_script(tmp_path, script, "cli", sdk=sdk)
    assert "box-agent install-browser" in output
    assert "Do not ask the user to choose another generator" in output
    assert "ask the user to choose HTML" not in output
    assert "Ask the user to choose:" not in output
    assert "Settings -> Plugins" not in output


@pytest.mark.parametrize("script", SCRIPTS_WITH_BROWSER_HINT)
@pytest.mark.parametrize("entry", ["acp", "python", None])
@pytest.mark.parametrize("sdk", [True, False])
def test_non_cli_sessions_keep_the_html_or_pptx_choice(tmp_path, script, entry, sdk):
    """The client keeps its card even before its browser runtime delivers an SDK."""
    output = _run_export_script(tmp_path, script, entry, sdk=sdk)
    assert "ask the user to choose HTML" in output or "Ask the user to choose:" in output
    assert "Office Raccoon" in output
    assert "box-agent install-browser" not in output
    assert "Do not ask the user" not in output

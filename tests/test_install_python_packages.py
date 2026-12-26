"""Explicit Python package installation shares the active execute_code runtime."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.tools import jupyter_tool as jt
from box_agent.tools.runtime import SkillRuntime, SkillRuntimeContext
from box_agent.tools.setup import resolve_workspace_tool_availability
from box_agent.tools.skill_execution_env import build_skill_execution_env


def test_installer_only_available_with_sandbox():
    config = Config(llm=LLMConfig(api_key='test'), agent=AgentConfig(), tools=ToolsConfig())
    for enabled in (True, False):
        tools = resolve_workspace_tool_availability(config, sandbox_mode=enabled)
        assert ("install_python_packages" in tools) is enabled
        assert ("execute_code" in tools) is enabled


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(jt, "RUNTIME_PACKAGES_DIR", tmp_path / "runtime-packages")
    monkeypatch.setattr(jt.JupyterSandboxTool, "_sandbox_env", None)
    monkeypatch.setattr(jt.JupyterSandboxTool, "_sandbox_env_key", None)
    return jt.JupyterSandboxTool(
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )


@pytest.mark.asyncio
async def test_explicit_install_uses_active_kernel_without_replaying_code(sandbox, monkeypatch):
    env = sandbox._get_sandbox_env()
    monkeypatch.setattr(jt, "IS_FROZEN", True)
    sandbox._session_id = "current"
    session = SimpleNamespace(sandbox_env=env, execute=AsyncMock())
    monkeypatch.setitem(sandbox._sessions, sandbox._session_key("current"), session)
    monkeypatch.setattr(sandbox, "runtime_preparer", AsyncMock())
    spawn = AsyncMock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(jt, "_create_sandbox_process", spawn)
    monkeypatch.setattr(jt, "_communicate_sandbox_process", AsyncMock(return_value=(b"", b"")))
    names = ["a-nonlisted-package", "some_lib.name"]
    result = await jt.InstallPythonPackagesTool(sandbox).invoke({"packages": names})
    assert result.success
    sandbox.runtime_preparer.assert_not_awaited()
    session.execute.assert_not_awaited()
    args = spawn.await_args.args
    assert args[0] == str(env.python_path)
    assert args[args.index("--target") + 1] == str(jt.RUNTIME_PACKAGES_DIR)
    assert args[-2:] == tuple(names)
    # Implicit repairs keep the existing frozen-runtime policy.
    assert not (await env.install_packages(names))[0]
    assert spawn.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("packages", [[], ["-e"], ["good", "--target"], ["../file"], ["a@b"], ["https://invalid"], ["a;id"], [None], "pkg"])
async def test_invalid_names_do_not_start_installation(sandbox, packages, monkeypatch):
    prepare = AsyncMock()
    monkeypatch.setattr(sandbox, "runtime_preparer", prepare)
    result = await jt.InstallPythonPackagesTool(sandbox).execute(packages)
    assert not result.success
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_install_does_not_leak_pip_output_or_block_retry(sandbox, monkeypatch):
    install = AsyncMock(side_effect=[(False, "No matching distribution found: private-url"), (True, "")])
    monkeypatch.setattr(sandbox._get_sandbox_env(), "_runtime_python_install", install)
    tool = jt.InstallPythonPackagesTool(sandbox)
    result = await tool.execute(["not-found"])
    assert not result.success and "No matching distribution" in result.error
    assert "private-url" not in result.error
    assert (await tool.execute(["humanize"])).success


@pytest.mark.asyncio
async def test_installer_does_not_change_user_selected_python(sandbox, monkeypatch):
    env = jt.SandboxEnvironment(python_path=Path(sys.executable))
    sandbox._session_id = "custom"
    monkeypatch.setitem(sandbox._sessions, sandbox._session_key("custom"), SimpleNamespace(sandbox_env=env))
    monkeypatch.setattr(env, "install_packages", AsyncMock())
    assert not (await jt.InstallPythonPackagesTool(sandbox).execute(["humanize"])).success
    env.install_packages.assert_not_awaited()


@pytest.mark.parametrize("shared", [True, False])
def test_shell_only_inherits_extra_packages_for_the_same_runtime(tmp_path, shared):
    paths = {"BOX_AGENT_PYTHON": sys.executable,
             "BOX_AGENT_SANDBOX_PYTHON": sys.executable if shared else "other"}
    context = SkillRuntimeContext({"python": SkillRuntime("python", "available", "host", env_vars=paths)})
    env = build_skill_execution_env(context, base_env={"BOX_AGENT_HOME": str(tmp_path)}, home_dir=tmp_path)
    assert (str(tmp_path / "runtime-packages") in env["PYTHONPATH"].split(os.pathsep)) is shared


def test_first_kernel_can_import_packages_added_after_failed_import(sandbox):
    env = sandbox._get_sandbox_env()
    assert not jt.RUNTIME_PACKAGES_DIR.exists()
    spec = env.get_kernel_spec()
    assert jt.RUNTIME_PACKAGES_DIR.is_dir()
    assert str(jt.RUNTIME_PACKAGES_DIR) in spec["argv"][2] or repr(str(jt.RUNTIME_PACKAGES_DIR)) in spec["argv"][2]


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_out", [True, False])
async def test_unavailable_host_does_not_install_into_another_environment(sandbox, monkeypatch, timed_out):
    monkeypatch.setattr(sandbox, "runtime_preparer", AsyncMock(side_effect=TimeoutError if timed_out else None))
    monkeypatch.setattr(jt.SandboxEnvironment, "_resolve_python_override", lambda env: None)
    fallback = AsyncMock()
    monkeypatch.setattr(sandbox, "_get_sandbox_env", fallback)
    result = await jt.InstallPythonPackagesTool(sandbox).execute(["humanize"])
    assert not result.success and "local_environment" in result.error
    fallback.assert_not_called()

"""Full-suite entry points preserve coverage and stop on failed gates."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
TEST_SCRIPT = ROOT / "general_review/ci/test.sh"
PREFLIGHT = ROOT / "general_review/ci/preflight.sh"
TIMEOUT_TEST = "tests/test_mcp.py::test_connection_timeout_on_unreachable_server"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="Bash CI entry points run on Unix/WSL")


@pytest.fixture
def fake_uv(tmp_path, monkeypatch):
    if not shutil.which("bash"):
        pytest.skip("Bash is required for the CI entry points")
    # Exercise the Darwin-only gate explicitly, independently of the test host.
    uname = tmp_path / "uname"
    uname.write_text('#!/bin/sh\necho "${PREFLIGHT_TEST_OS:-Linux}"\n')
    uname.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    executable = tmp_path / "uv"
    code = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "with Path(os.environ['PREFLIGHT_TEST_CALLS']).open('a') as f:\n"
        "    f.write(json.dumps({'args': args, 'workers': os.environ.get('PYTEST_XDIST_AUTO_NUM_WORKERS'), "
        "'repl_node': os.environ.get('BOX_AGENT_TEST_REPL_NODE'), "
        "'pythonpath': os.environ.get('PYTHONPATH')}) + '\\n')\n"
        "if 'general_review.ci.prepare_repl_node' in args: print('/fixture/managed node/bin/node')\n"
        "sys.exit(23 if os.environ.get('PREFLIGHT_FAIL_COMMAND') in args else 0)\n"
    )
    executable.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(code)} \"$@\"\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("PREFLIGHT_TEST_CALLS", str(calls))
    monkeypatch.delenv("PREFLIGHT_TEST_OS", raising=False)
    monkeypatch.delenv("PREFLIGHT_FAIL_COMMAND", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    return calls


def _run(script, *args):
    return subprocess.run(["bash", str(script), *args], cwd=ROOT, capture_output=True, text=True, timeout=10)


def test_github_only_adds_older_python_versions_for_release_prs():
    jobs = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())["jobs"]
    assert jobs["test"]["strategy"]["matrix"]["python-version"] == ["3.12"]
    smoke = jobs["release-smoke"]
    assert smoke["if"] == (
        "github.event_name == 'pull_request' && github.base_ref == 'main' && "
        "startsWith(github.head_ref, 'feat/agent-')"
    )
    assert smoke["strategy"]["matrix"]["python-version"] == ["3.10", "3.11"]
    assert smoke["env"]["UV_PYTHON"] == "${{ matrix.python-version }}"


@pytest.mark.parametrize("branch", ["feat/agent-1.0.11", "feat/agent-tools"])
def test_release_smoke_runs_only_focused_tests_on_version_branches(fake_uv, monkeypatch, branch):
    # 直接执行工作流中的 Bash，验证同前缀的普通分支不会安装依赖或启动测试。
    monkeypatch.setenv("GITHUB_HEAD_REF", branch)
    job = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())["jobs"]["release-smoke"]
    script = next(step["run"] for step in job["steps"] if "run" in step)
    result = subprocess.run(["bash", "-e", "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    if branch == "feat/agent-tools":
        assert not fake_uv.exists()
        return
    sync, imports, cli, tests = [json.loads(line)["args"] for line in fake_uv.read_text().splitlines()]
    assert sync[0] == "sync" and "--no-default-groups" in sync
    assert "box_agent.acp.server" in imports[-1]
    assert cli[-2:] == ["box-agent", "--help"]
    assert "tests/test_desktop_run_delivery.py::test_acp_send_failure_does_not_return_normal_completion" in tests
    assert "tests/" not in tests


@pytest.mark.parametrize("entry", ["local", "preflight", "github"])
def test_full_suite_entries_share_bounded_parallelism_and_original_coverage(fake_uv, entry):
    if entry == "github":
        workflow = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
        step = next(step for step in workflow["jobs"]["test"]["steps"] if step.get("name") == "Run pytest")
        result = subprocess.run(["bash", "-c", step["run"]], cwd=ROOT, capture_output=True, text=True, timeout=10)
    else:
        result = _run(PREFLIGHT if entry == "preflight" else TEST_SCRIPT)
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line)["args"] for line in fake_uv.read_text().splitlines()]
    pytest_call, acp_call = [args for args in calls if args[:2] == ["run", "pytest"]]
    assert acp_call == [
        "run", "pytest", "test_workspace/acp_eval/tests", "-q", "--tb=short",
        "-n", "auto", "--maxprocesses=2", "--dist=load", "--durations=20",
    ]
    assert pytest_call[:3] == ["run", "pytest", "tests/"]
    assert pytest_call[pytest_call.index("-n") + 1] == "auto"
    assert "--maxprocesses=4" in pytest_call
    assert "--dist=loadfile" in pytest_call
    assert "--durations=20" in pytest_call
    assert not {"-k", "-m", "--lf", "--last-failed"}.intersection(pytest_call)
    assert not any(arg.startswith("--ignore") for arg in pytest_call)
    assert pytest_call.count("--deselect") == 1
    assert pytest_call[pytest_call.index("--deselect") + 1] == TIMEOUT_TEST
    if entry == "preflight":
        assert calls[0] == ["sync", "--frozen", "--all-extras"]
        assert calls[1] == ["run", "python", "-m", "compileall", "-q", "box_agent"]
        assert calls[2] == pytest_call
        assert calls[3:] == [acp_call, ["build"]]
    else:
        assert calls == [pytest_call, acp_call]


@pytest.mark.parametrize("failed_gate,count", [
    ("sync", 1), ("compileall", 2), ("pytest", 3),
    ("test_workspace/acp_eval/tests", 4),
])
def test_preflight_stops_before_later_gates_when_a_command_fails(fake_uv, monkeypatch, failed_gate, count):
    monkeypatch.setenv("PREFLIGHT_FAIL_COMMAND", failed_gate)
    result = _run(PREFLIGHT)
    assert result.returncode == 23
    calls = [json.loads(line)["args"] for line in fake_uv.read_text().splitlines()]
    assert len(calls) == count
    assert failed_gate in calls[-1]


@pytest.mark.parametrize("fail_setup", [False, True])
def test_macos_preflight_requires_managed_repl_node_before_pytest(fake_uv, monkeypatch, fail_setup):
    monkeypatch.setenv("PREFLIGHT_TEST_OS", "Darwin")
    gate = ["run", "python", "-m", "general_review.ci.prepare_repl_node"]
    if fail_setup:
        monkeypatch.setenv("PREFLIGHT_FAIL_COMMAND", gate[-1])
    result = _run(PREFLIGHT)
    calls = [json.loads(line) for line in fake_uv.read_text().splitlines()]
    assert calls[2]["args"] == gate
    if fail_setup:
        assert result.returncode == 23
        assert len(calls) == 3
    else:
        assert result.returncode == 0, result.stderr
        assert calls[3]["args"][:3] == ["run", "pytest", "tests/"]
        assert calls[3]["repl_node"] == "/fixture/managed node/bin/node"


def test_full_suite_preserves_standard_serial_worker_override(fake_uv, monkeypatch):
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "0")
    result = _run(TEST_SCRIPT)
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in fake_uv.read_text().splitlines()]
    assert len(calls) == 2
    assert all(call["workers"] == "0" for call in calls)


def test_context_cache_gate_keeps_focused_selection_then_parallel_offline_tests(fake_uv):
    result = _run(TEST_SCRIPT, "--context-cache-only")
    assert result.returncode == 0, result.stderr
    focused, offline = [json.loads(line)["args"] for line in fake_uv.read_text().splitlines()]
    assert {arg for arg in focused if arg.startswith("tests/")} == {
        "tests/test_context_cache_eval.py",
        "tests/test_table_quality_eval.py",
        "tests/test_table_execution_gate.py",
        "tests/test_skill_recovery_gate.py",
        "tests/test_compaction_budget_convergence.py",
        "tests/test_stable_request_prefix.py",
        "tests/test_stable_tool_exposure.py",
        "tests/test_skill_append_only_context.py",
        "tests/test_compaction_resource_retention.py",
        "tests/test_openai_cache_usage.py",
        "tests/test_stable_acp_protocol.py",
        "tests/test_tool_call_routing.py",
        "tests/test_tool_interface_sessions.py",
        "tests/test_stable_session_adapters.py",
    }
    assert "-n" not in focused
    assert offline[:3] == ["run", "pytest", "test_workspace/acp_eval/tests"]
    assert "--maxprocesses=2" in offline
    assert "--dist=load" in offline
    assert "--deselect" not in offline


def test_offline_tests_preserve_existing_pythonpath_without_changing_main_tests(fake_uv, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/fixture/existing")
    result = _run(TEST_SCRIPT)
    assert result.returncode == 0, result.stderr
    main, offline = [json.loads(line) for line in fake_uv.read_text().splitlines()]
    assert main["pythonpath"] == "/fixture/existing"
    assert offline["pythonpath"] == "test_workspace/acp_eval/src" + os.pathsep + "/fixture/existing"

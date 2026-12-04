"""Evaluation deadlines must expose, rather than hide, runtime wait policy."""
import json
import subprocess
import sys

import pytest

from acp_eval import batch_runner


@pytest.mark.parametrize("returncode,output,expected", [
    (0, "  policy\n", "policy"),
    (0, "", None),
    (0, " \n", None),
    (1, "partial policy", None),
])
def test_probe_returns_only_successful_nonempty_output(
    tmp_path, monkeypatch, returncode, output, expected,
):
    def run(command, **kwargs):
        assert kwargs["cwd"] == tmp_path
        assert 0 < kwargs["timeout"] <= 5
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["stderr"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(command, returncode, stdout=output)

    monkeypatch.setattr(batch_runner.subprocess, "run", run)

    assert batch_runner._command_value(["runtime-python", "-c", "probe"], tmp_path) == expected


@pytest.mark.parametrize("error", [
    FileNotFoundError("runtime interpreter unavailable"),
    subprocess.TimeoutExpired("runtime-python", 5),
])
def test_failed_or_timed_out_probe_preserves_explicit_task_deadline(
    tmp_path, monkeypatch, error,
):
    def run(*args, **kwargs):
        assert 0 < kwargs["timeout"] <= 5
        raise error

    monkeypatch.setattr(batch_runner.subprocess, "run", run)

    budget = batch_runner._timeout_budget(tmp_path, "runtime-python", 180)

    assert budget["status"] == "unavailable"
    assert budget["provider_stale_seconds"] is None
    assert budget["minimum_task_seconds"] is None
    assert budget["effective_task_seconds"] == 180


@pytest.mark.parametrize("override,expected_wait", [(None, 600), ("900", 900)])
def test_real_probe_reads_isolated_config_and_honors_environment_override(
    tmp_path, monkeypatch, override, expected_wait,
):
    profile = tmp_path / "profile"
    config_dir = profile / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        "api_key: test-only\nmodel: test-model\nagent:\n  provider_stale_seconds: 600\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    if override is None:
        monkeypatch.delenv("BOX_AGENT_PROVIDER_STALE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("BOX_AGENT_PROVIDER_STALE_SECONDS", override)

    budget = batch_runner._timeout_budget(tmp_path, sys.executable, None)

    assert budget["status"] == "aligned"
    assert budget["provider_stale_seconds"] == expected_wait
    assert budget["max_provider_stale_recoveries"] == 3
    assert budget["minimum_task_seconds"] == expected_wait * 5 + 60
    assert budget["effective_task_seconds"] == expected_wait * 5 + 60


@pytest.mark.parametrize("wait,requested,effective,status", [
    (300, None, 2700, "aligned"),
    (600, None, 3060, "aligned"),
    (300, 180, 180, "constrained"),
    (300, 1800, 1800, "aligned"),
])
def test_task_budget_covers_recovery_and_completion_without_changing_model_wait(
    tmp_path, monkeypatch, wait, requested, effective, status,
):
    monkeypatch.setattr(batch_runner, "_command_value", lambda *_: json.dumps({
        "provider_stale_seconds": wait, "max_provider_stale_recoveries": 3,
    }))
    budget = batch_runner._timeout_budget(tmp_path, "python", requested)
    assert budget["effective_task_seconds"] == effective
    assert budget["provider_stale_seconds"] == wait
    assert budget["minimum_task_seconds"] == wait * 5 + 60
    assert budget["status"] == status


@pytest.mark.parametrize("probe", [None, "bad json", '{"provider_stale_seconds":NaN}',
                                    '{"provider_stale_seconds":300,"max_provider_stale_recoveries":-1}'])
def test_unavailable_policy_is_recorded_without_inventing_a_model_budget(tmp_path, monkeypatch, probe):
    monkeypatch.setattr(batch_runner, "_command_value", lambda *_: probe)
    budget = batch_runner._timeout_budget(tmp_path, "python", 180)
    assert budget["status"] == "unavailable"
    assert budget["provider_stale_seconds"] is None
    assert budget["effective_task_seconds"] == 180

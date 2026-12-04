import os
import subprocess
import sys

import pytest

from test_workspace.verifier_result import classify_pytest_result


@pytest.mark.parametrize("source,status,reward", [
    ("def test_result():\n    assert 2 + 2 == 4\n", "passed", 1),
    ("def test_result():\n    assert 2 + 2 == 5\n", "failed", 0),
    ("import _missing_benchmark_verifier_dependency_20261204\n", "unverified", None),
    ("import pytest\n@pytest.fixture\ndef setup():\n    raise RuntimeError('submitted code rejected input')\n"
     "def test_result(setup):\n    pass\n", "failed", 0),
    ("import pytest\n@pytest.mark.skip(reason='not evaluated')\ndef test_result():\n    pass\n", "unverified", None),
])
def test_real_pytest_outcomes_keep_collection_errors_separate_from_test_failures(tmp_path, source, status, reward):
    test = tmp_path / "test_original.py"
    test.write_text(source)
    report = tmp_path / "junit.xml"
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""}
    done = subprocess.run([sys.executable, "-m", "pytest", str(test), "-c", os.devnull,
                           "--junitxml", str(report), "-q"], cwd=tmp_path, env=env,
                          capture_output=True, timeout=15)
    result = classify_pytest_result(done.returncode, report)
    assert result["status"] == status
    assert result["reward"] == reward
    if "_missing_" in source:
        assert done.returncode == 2
        assert result["reason"] == "verifier_collection_or_interrupt_error"


@pytest.mark.parametrize("code", [0, 1])
def test_missing_report_never_becomes_a_quality_score(tmp_path, code):
    result = classify_pytest_result(code, tmp_path / "missing.xml")
    assert result["status"] == "unverified"
    assert result["reward"] is None


def test_timeout_preserves_unknown_quality_instead_of_failed_score(tmp_path):
    result = classify_pytest_result(-9, tmp_path / "junit.xml", timed_out=True)
    assert result["reason"] == "verifier_timeout"
    assert result["reward"] is None

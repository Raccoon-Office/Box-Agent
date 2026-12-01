import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/docx/scripts/probe_environment.py"


@pytest.fixture
def probe():
    spec = importlib.util.spec_from_file_location("docx_environment_probe", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_missing_optional_pdfinfo_preserves_available_document_capabilities(probe, monkeypatch):
    monkeypatch.setattr(probe.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(probe.shutil, "which", lambda name: None if name == "pdfinfo" else f"/tools/{name}")

    result = probe.probe_environment()

    assert result["commands"]["pdfinfo"] is None
    assert result["commands"]["soffice"] == "/tools/soffice"
    assert result["commands"]["pdftoppm"] == "/tools/pdftoppm"
    assert result["python_modules"] == {"docx": {"available": True}, "pypdf": {"available": True}}


def test_missing_or_broken_python_module_does_not_hide_other_results(probe, monkeypatch):
    def find(name):
        if name == "docx":
            raise ValueError("invalid optional module spec")
        return None

    monkeypatch.setattr(probe.importlib.util, "find_spec", find)
    monkeypatch.setattr(probe.shutil, "which", lambda name: None)
    result = probe.probe_environment()

    assert result["python_modules"]["docx"] == {"available": False, "error": "ValueError"}
    assert result["python_modules"]["pypdf"] == {"available": False}
    assert set(result["commands"]) == {"node", "pandoc", "soffice", "pdftoppm", "pdfinfo"}
    assert all(value is None for value in result["commands"].values())
    assert "ready" not in result  # Discovery does not certify a task or an output.


def test_probe_cli_reports_facts_without_requiring_optional_executables(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=tmp_path,
        env={**os.environ, "PATH": str(tmp_path)}, capture_output=True, text=True, timeout=10,
    )

    assert result.returncode == 0, result.stderr
    facts = json.loads(result.stdout)
    assert all(value is None for value in facts["commands"].values())
    assert set(facts["python_modules"]) == {"docx", "pypdf"}

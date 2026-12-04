"""Classify local pytest verification without inventing scores on runner errors."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def classify_pytest_result(
    exit_code: int | None, junit_path: Path, *, timed_out: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "unverified", "reward": None, "reason": None,
        "verifier_exit_code": exit_code, "checks": [], "passed_checks": 0,
        "total_checks": 0,
    }
    if timed_out:
        result["reason"] = "verifier_timeout"
        return result
    if exit_code not in (0, 1):
        result["reason"] = {
            2: "verifier_collection_or_interrupt_error", 3: "verifier_internal_error",
            4: "verifier_usage_error", 5: "verifier_collected_no_tests",
        }.get(exit_code, "verifier_execution_error")
        return result
    try:
        tree = ET.parse(junit_path)
        for node in tree.getroot().iter("testcase"):
            status = ("failed" if node.find("failure") is not None else "error" if node.find("error") is not None
                      else "skipped" if node.find("skipped") is not None else "passed")
            result["checks"].append({"name": node.attrib.get("name"), "status": status,
                                     "seconds": node.attrib.get("time")})
    except (OSError, ET.ParseError):
        result["reason"] = "verifier_report_missing_or_invalid"
        return result
    result["total_checks"] = len(result["checks"])
    result["passed_checks"] = sum(c["status"] == "passed" for c in result["checks"])
    if not result["checks"]:
        result["reason"] = "verifier_collected_no_tests"
    elif exit_code == 0 and result["passed_checks"] == result["total_checks"]:
        result.update(status="passed", reward=1)
    elif exit_code == 1 and any(c["status"] in {"failed", "error"} for c in result["checks"]):
        # A collected test/setup error may be caused by the submitted code.
        # Keep it failed rather than treating every pytest error as environment.
        result.update(status="failed", reward=0)
    else:
        result["reason"] = "verifier_incomplete_or_inconsistent_report"
    return result

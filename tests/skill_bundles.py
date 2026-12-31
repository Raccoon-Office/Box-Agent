"""Test prerequisites for optional source bundles outside the SH distribution."""

import json
import os
from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parents[1] / "box_agent/skills"
_MANIFEST = json.loads((_ROOT / "_manifest.json").read_text(encoding="utf-8"))
_DECLARED = {Path(item["path"]).parts[0] for item in _MANIFEST["skills"]}


def bundle_omitted(directory: str) -> bool:
    return directory not in _DECLARED and not (_ROOT / directory).exists()


def requires_bundle(directory: str, *, source_env: str = ""):
    # Still check declared, partially installed and explicitly supplied bundles.
    return pytest.mark.skipif(
        bundle_omitted(directory) and not (source_env and source_env in os.environ),
        reason=f"Optional Skill bundle not shipped: {directory}",
    )

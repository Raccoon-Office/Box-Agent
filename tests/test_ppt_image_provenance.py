"""Image providers may identify a tool without disclosing its model version."""
import importlib.util
import json
from pathlib import Path
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("ppt_image_provenance_dsl", SCRIPTS / "dsl.py")
DSL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DSL)


def setup_source(tmp_path, identity, *, prompt="assets/hero.prompt.txt"):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "hero.png").write_bytes(b"image bytes are read by the separate image validator")
    (assets / "hero.prompt.txt").write_text("A generic workshop illustration", encoding="utf-8")
    record = {"file": "hero.png", "role": "scene_illustration", "origin": "image_generation",
              "prompt_file": prompt, **identity}
    (assets / "sources.json").write_text(json.dumps([record]), encoding="utf-8")
    return {"tag": "img", "asset": str(assets / "hero.png"), "path": "slide_01/img[1]"}


@pytest.mark.parametrize("identity", [
    {"model": "provider-returned-model"},
    {"model": None, "model_disclosed": False, "generation_tool": "image_gen"},
])
def test_generated_image_keeps_real_provider_identity(tmp_path, identity):
    payload = setup_source(tmp_path, identity)
    DSL.check_image_sources(tmp_path, payload)


@pytest.mark.parametrize("identity", [
    {}, {"generation_tool": "image_gen"},
    {"model": None, "model_disclosed": False, "generation_tool": " "},
])
def test_missing_model_requires_explicit_tool_and_disclosure_state(tmp_path, identity):
    payload = setup_source(tmp_path, identity)
    with pytest.raises(DSL.DeckError, match="真实模型/工具记录"):
        DSL.check_image_sources(tmp_path, payload)


@pytest.mark.parametrize("prompt", ["assets/missing.prompt.txt", "outside.prompt.txt"])
def test_tool_identity_does_not_bypass_prompt_requirement(tmp_path, prompt):
    payload = setup_source(tmp_path, {"model": None, "model_disclosed": False,
                                      "generation_tool": "image_gen"}, prompt=prompt)
    (tmp_path / "outside.prompt.txt").write_text("outside", encoding="utf-8")
    with pytest.raises(DSL.DeckError, match="提示词文件"):
        DSL.check_image_sources(tmp_path, payload)

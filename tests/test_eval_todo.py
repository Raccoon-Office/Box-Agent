"""Isolated desktop-scenario Todo evaluation."""

from types import SimpleNamespace

from box_agent.config import Config
from scripts import eval_todo
from scripts.eval_todo import build_agent, request_model


def test_eval_uses_direct_id_only_for_matching_endpoint_and_model():
    desktop = "sn-sensenova-6-8-flash-lite"
    llm = SimpleNamespace(api_base="https://token.sensenova.cn/v1/", model=desktop)
    assert request_model(llm) == "sensenova-6.8-flash-lite"
    assert llm.model == desktop
    llm.api_base = "https://example.org/v1"
    assert request_model(llm) == desktop
    llm.api_base = "https://token.sensenova.cn/v1"
    llm.model = "sensenova-other"
    assert request_model(llm) == "sensenova-other"


def test_direct_eval_uses_own_key_without_desktop_auth(tmp_path):
    profile = tmp_path / "profile.yaml"
    profile.write_text(
        "provider: openai\napi_base: https://token.sensenova.cn/v1\n"
        "model: sn-sensenova-6-8-flash-lite\napi_key: test-only\n",
        encoding="utf-8",
    )
    llm = Config.from_yaml(profile).llm
    agent = build_agent(llm, tmp_path, None, None)
    assert agent.llm.api_base == "https://token.sensenova.cn/v1"
    assert agent.llm.model == "sensenova-6.8-flash-lite"
    assert agent.llm.api_key == "test-only"
    assert agent.llm.auth_file == ""


async def test_eval_can_fill_a_single_missing_case(tmp_path, monkeypatch):
    profile = tmp_path / "profile.yaml"
    profile.write_text("model: sn-sensenova-6-8-flash-lite\napi_key: test-only\n")
    sample = {"cases": [], "capabilities": [], "externalUrls": []}
    calls = []

    async def capture(root, llm, name, example, mode):
        calls.append((name, mode))
        return {"stop": "end_turn", "errors": []}

    monkeypatch.setattr(eval_todo, "run_case", capture)
    monkeypatch.setattr(eval_todo.tempfile, "mkdtemp", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(eval_todo, "examples", lambda _: {eval_todo.CASES["flow"][0]: sample})
    args = SimpleNamespace(mode="natural", cases=["flow"], catalog=None, config=profile)
    await eval_todo.main(args)
    assert calls == [("flow", "natural")]

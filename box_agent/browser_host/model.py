"""Single-destination Raccoon test model adapter."""

from collections.abc import AsyncIterator
from contextlib import aclosing
from hashlib import sha256
from pathlib import Path
from time import monotonic

import httpx
import yaml

from ..auth import read_auth_org_code, read_auth_token_file
from ..llm.llm_wrapper import LLMClient
from ..llm.reasoning import REASONING_EFFORTS, normalize_raccoon_thinking
from ..retry import RetryConfig
from ..schema import LLMProvider, Message, StreamEvent
from ..tools.base import Tool

TEST_GATEWAY = "https://code-test.xiaohuanxiong.com/api/web/llm/v2"
# Keep only one short-lived account snapshot. Never cache bearer tokens.
_cached: tuple[tuple[Path, bytes, str], float, dict] | None = None


def authenticated(auth: Path | None) -> bool:
    """Never resolve a missing login through desktop state or environment tokens."""
    if not auth:
        return False
    config = auth.with_name("config.yaml")
    if not config.is_file():
        return False
    data = yaml.safe_load(config.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or str(data.get("api_base", "")).rstrip("/") != TEST_GATEWAY:
        raise ValueError("需要专用的测试环境配置。")
    return bool(read_auth_token_file(auth))


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _parse_catalog(payload: dict) -> dict:
    """Match Lab's chat routing IDs, default aliases and picker visibility."""
    data = payload.get("data") if isinstance(payload, dict) else None
    categories = data.get("categories") if isinstance(data, dict) else None
    if not isinstance(categories, list) or payload.get("code") != 0:
        raise ValueError("模型目录不可用。")
    chat = next((c for c in categories if isinstance(c, dict) and c.get("type") == "chat"), {})
    default = _text(chat.get("default_model"))
    models: dict[str, dict] = {}
    for raw in chat["models"] if isinstance(chat.get("models"), list) else []:
        if not isinstance(raw, dict):
            continue
        name = _text(raw.get("model_name", raw.get("name")))
        if not name or name in models:
            continue
        if raw.get("name") == default:
            default = name
        params = raw.get("params")
        cap = normalize_raccoon_thinking(
            params.get("raccoon_thinking") if isinstance(params, dict) else None
        )
        tags = raw.get("tags")
        item = models[name] = {
            "name": name,
            "description": _text(raw.get("description")) or name,
            "displayDescription": _text(raw.get("display_description")),
            "visible": raw.get("visible") is not False,
            "tags": [_text(tag).lower() for tag in tags if _text(tag)] if isinstance(tags, list) else [],
            "thinkingProtocol": "catalog",
        }
        if cap:
            item["raccoonThinking"] = {
                "managed": cap.get("managed", True), "supported": cap["supported"],
                "can_disable": cap["can_disable"],
                "display_levels": [{"label": entry["label"], "value": entry["value"]}
                                   for entry in cap["display_levels"]],
                **({"default_level": cap["default_level"]} if "default_level" in cap else {}),
            }
            efforts = raw.get("reasoning_efforts")
            if cap.get("managed") is False and isinstance(efforts, list):
                item["reasoningEfforts"] = [e for e in REASONING_EFFORTS if e in efforts]
    if not models:
        raise ValueError("模型目录为空。")
    if default not in models:
        default = next(iter(models))

    def work(entry: dict) -> bool:
        return "raccoon-work" in (entry["name"].lower(), entry["description"].lower())

    automatic = None
    if any("auto" in entry["tags"] for entry in models.values()):
        automatic = default if work(models[default]) else next(
            (key for key, entry in models.items() if entry["visible"] and work(entry)), None
        )
    return {"defaultModel": default, "models": [
        entry for key, entry in models.items()
        if key == default or (entry["visible"] and (not work(entry) or key == automatic))
    ]}


async def catalog(auth: Path | None, fallback: str) -> dict:
    global _cached
    if not auth or not authenticated(auth):
        raise ValueError("请先登录测试环境。")
    token, org = read_auth_token_file(auth), read_auth_org_code(auth)
    if not token:
        raise ValueError("请先登录测试环境。")
    key = (auth, sha256(token.encode()).digest(), org)
    if _cached and _cached[0] == key and _cached[1] > monotonic():
        return _cached[2]
    headers = {"Authorization": f"Bearer {token}"}
    if org:
        headers["X-Org-Code"] = org
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=10) as http:
            response = await http.get(f"{TEST_GATEWAY}/model_catalog", headers=headers)
            response.raise_for_status()
            result = _parse_catalog(response.json())
    except (httpx.HTTPError, ValueError):
        raise ValueError("测试环境模型目录不可用。") from None
    if read_auth_token_file(auth) != token or read_auth_org_code(auth) != org:
        raise ValueError("登录状态已更新。")
    _cached = (key, monotonic() + 30, result)
    return result


async def validate_selection(auth: Path | None, fallback: str, data: dict) -> dict:
    choices = await catalog(auth, fallback)
    name = data.get("model", fallback or choices["defaultModel"])
    item = next((m for m in choices["models"] if m["name"] == name), None)
    if item is None:
        raise ValueError("模型不可用。")
    cap = item.get("raccoonThinking")
    result = {"model": name, "thinkingEnabled": False, "raccoonThinking": cap}
    enabled = data.get("thinkingEnabled")
    if "thinkingEnabled" in data and type(enabled) is not bool:
        raise ValueError("思考开关无效。")
    if cap and cap["managed"] and cap["supported"]:
        level = data.get("raccoonThinkingLevel", cap["default_level"])
        allowed = [e["value"] for e in cap["display_levels"]]
        if cap["can_disable"]:
            allowed.append("off")
        if level not in allowed or "reasoningEffort" in data:
            raise ValueError("思考档位不可用。")
        result.update(raccoonThinkingLevel=level, thinkingEnabled=level != "off")
    elif cap and not cap["managed"] and "raccoonThinkingLevel" not in data:
        if "reasoningEffort" in data:
            effort = data["reasoningEffort"]
            if effort not in item.get("reasoningEfforts", []):
                raise ValueError("推理强度不可用。")
            result.update(reasoningEffort=effort, thinkingEnabled=effort != "fast")
        else:
            result["thinkingEnabled"] = bool(enabled)
    elif "reasoningEffort" in data or "raccoonThinkingLevel" in data:
        raise ValueError("此模型不支持思考设置。")
    if enabled is not None and result["thinkingEnabled"] != enabled:
        raise ValueError("思考开关与档位不一致。")
    return result


def create_client(auth: Path, selection: dict) -> LLMClient:
    if not authenticated(auth):
        raise ValueError("请先登录测试环境。")
    model = selection["model"]
    client = LLMClient(
        provider=LLMProvider.OPENAI, api_base=TEST_GATEWAY, model=model,
        api_key="", auth_file=str(auth),
        retry_config=RetryConfig(single_attempt=True), timeout=120,
    )
    # Do not forward even the request body to another destination.
    client._client.client._client.follow_redirects = False
    if selection.get("raccoonThinking"):
        client._client.raccoon_thinking_models = {model: selection["raccoonThinking"]}
    if selection.get("raccoonThinkingLevel"):
        client = client.for_raccoon_thinking_level(selection["raccoonThinkingLevel"])
    if selection.get("reasoningEffort"):
        client = client.for_reasoning_effort(selection["reasoningEffort"])
    return client


def wire_tools(specs: object) -> list[dict]:
    """Forward Worker schemas without granting any authority to execute their names."""
    if not isinstance(specs, list):
        raise ValueError("工具列表无效。")
    seen = set()
    tools = []
    for spec in specs:
        if (not isinstance(spec, dict) or not _text(spec.get("name")) or spec["name"] in seen
                or not isinstance(spec.get("description"), str) or not isinstance(spec.get("parameters"), dict)):
            raise ValueError("工具声明无效。")
        seen.add(spec["name"])
        tools.append({"type": "function", "function": {
            key: spec[key] for key in ("name", "description", "parameters")
        }})
    return tools


async def generate(
    messages: list[Message], tools: list[Tool] | list[dict], model: str, turn: str, auth: Path,
    *, selection: dict | None = None, call_kind: str = "", session_id: str = "",
    thinking: bool | None = None, max_output_tokens: int | None = None,
) -> AsyncIterator[StreamEvent]:
    settings = selection or {"model": model}
    async with aclosing(create_client(auth, settings)) as client:
        async with aclosing(client.generate_stream(
            messages, tools, turn_id=turn, session_id=session_id, call_kind=call_kind,
            thinking_enabled=settings.get("thinkingEnabled", False) if thinking is None else thinking,
            max_output_tokens=max_output_tokens,
        )) as stream:
            async for event in stream:
                yield event

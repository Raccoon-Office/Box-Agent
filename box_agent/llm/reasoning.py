"""Validated, provider-independent session reasoning choices."""
from typing import Literal, cast

ReasoningEffort = Literal["fast", "low", "medium", "high", "xhigh", "max"]
REASONING_EFFORTS = ("fast", "low", "medium", "high", "xhigh", "max")


def parse_reasoning_effort(value: object) -> ReasoningEffort | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in REASONING_EFFORTS:
        raise ValueError("reasoning_effort must be fast, low, medium, high, xhigh or max")
    return cast(ReasoningEffort, value)


RACCOON_THINKING_LEVELS = ("off", "level_1", "level_2", "level_3", "level_4", "level_5")


def parse_raccoon_thinking_level(value: object) -> str:
    if not isinstance(value, str) or value not in RACCOON_THINKING_LEVELS:
        raise ValueError("raccoon_thinking_level must be off or level_1 through level_5")
    return value


def normalize_raccoon_thinking(value: object) -> dict | None:
    """Unavailable/malformed catalog metadata must not enable unified controls."""
    if not isinstance(value, dict):
        return None
    managed = value.get("managed", True)
    if type(managed) is not bool:
        return None
    supported, can_disable = value.get("supported"), value.get("can_disable")
    levels, default = value.get("display_levels"), value.get("default_level")
    if type(supported) is not bool or type(can_disable) is not bool or not isinstance(levels, list):
        return None
    if not managed:
        return (dict(value) if not supported and not can_disable and levels == []
                and "default_level" not in value else None)
    if not supported:
        return dict(value) if can_disable and levels == [] and default == "off" else None
    names = []
    for item in levels:
        if not isinstance(item, dict) or item.get("value") not in RACCOON_THINKING_LEVELS[1:]:
            return None
        if not isinstance(item.get("label"), str) or not item["label"].strip():
            return None
        names.append(item["value"])
    if (not names or names != sorted(set(names)) or names[0] != "level_1"
            or (len(names) > 1 and names[-1] != "level_5")
            or default != ("off" if can_disable else "level_1")):
        return None
    return dict(value)


def is_raccoon_gateway(client: object) -> bool:
    """Whether requests go to the Raccoon gateway, which owns thinking control.

    The gateway filters provider-native thinking fields (``thinking``,
    ``reasoning_effort``, ``enable_thinking``) for ordinary models and only
    honours the top-level ``raccoon_thinking_level``. Either a hosted model
    profile with an ``authFile`` (the only path that attaches the thinking
    catalog) or a configured Raccoon gateway ``api_base`` (``xiaohuanxiong.com``
    subdomains, private deployment URL, or local gateway origin) marks it.
    A plain ``auth_file`` is not a signal: config.yaml always fills in a
    default path.
    """
    if hasattr(client, "raccoon_thinking_models"):
        return True
    from box_agent.auth import should_attach_auth_header

    return should_attach_auth_header(str(getattr(client, "api_base", "") or ""))


def unified_thinking_params(client: object, thinking_enabled: bool, *, main_chat: bool = True) -> dict | None:
    """None means legacy route; an empty dict means unified with backend defaults.

    Thinking off is always sent explicitly as ``off`` (``level_1`` when the
    catalog says the model cannot disable it), so the gateway never falls back
    to its old-client default for a request this client meant to keep quiet.
    """
    level = getattr(client, "raccoon_thinking_level", None)
    capabilities = getattr(client, "raccoon_thinking_models", {})
    capability = normalize_raccoon_thinking(capabilities.get(getattr(client, "model", None)))
    if capability is None:
        # Only an explicit choice for the bound model can fill a catalog gap.
        # Inherited choices and auxiliary calls still use the gateway default.
        if (main_chat and thinking_enabled and level is not None and getattr(client, "explicit_hosted_level", False)
                and is_raccoon_gateway(client)):
            return {"raccoon_thinking_level": level}
        return None
    if capability.get("managed") is False:
        return None
    if not thinking_enabled:
        level = "off"
    elif level is None or not capability["supported"]:
        return {}
    if level == "off" and not capability["can_disable"]:
        level = "level_1"
    return {"raccoon_thinking_level": level}

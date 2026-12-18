"""Batch selection is an application policy. The database claims its prefix atomically."""
from __future__ import annotations

from .contracts import Json


def assistant_prefix(candidates: list[Json]) -> int:
    """Never combine control events, different payers or different transports."""
    first = candidates[0]
    if first["type"] != "user.message":
        return 1
    route = first.get("acp", {})
    if route.get("cancelRequested") or "decision" in first["payload"]:
        return 1
    turns = {route.get("turnId")}
    for index, item in enumerate(candidates[1:], 1):
        peer = item.get("acp", {})
        if (item["type"] != "user.message" or peer.get("cancelRequested")
                or "decision" in item["payload"] or route.get("richCards") != peer.get("richCards")
                or route.get("payerKey") != peer.get("payerKey")
                or peer and peer["turnId"] in turns):
            return index
        turns.add(peer.get("turnId"))
    return len(candidates)

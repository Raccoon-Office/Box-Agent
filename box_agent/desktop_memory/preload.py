"""Render only complete, readable long-term memory entries."""

from __future__ import annotations

import base64
import json
import re

from ..memory import LONG_TERM_SECTIONS, format_long_term

_LEGACY_HEADER = re.compile(r"(?:^|\n\n)\[[\w-]+ @ core-v1:[\w-]+\]\n")


def prompt_permission(receipt: object, public_key: str, epoch: str, session: str, turn: str) -> tuple[int, str | None]:
    """Verify permission to reuse a scope. A denial can only remove optional memory."""
    if not public_key or not isinstance(receipt, dict):
        return 0, None
    sequence, scope, signature = receipt.get("sequence"), receipt.get("scope"), receipt.get("signature")
    if type(sequence) is not int or not 0 < sequence <= 2**53 - 1:
        return 0, None
    if not (isinstance(scope, str) and re.fullmatch(r"[0-9a-f]{64}", scope)
            and isinstance(signature, str) and re.fullmatch(r"[A-Za-z0-9_-]{86}", signature)):
        return sequence, None
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return sequence, None
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(public_key + "="))
        payload = json.dumps([epoch, session, turn, sequence, scope], ensure_ascii=False, separators=(",", ":"))
        key.verify(base64.urlsafe_b64decode(signature + "=="), payload.encode())
        return sequence, "memsense_memory:desktop:" + scope
    except (ValueError, InvalidSignature, UnsupportedAlgorithm):
        return sequence, None


def format_sections(sections, scope, *, max_chars=6000):
    if not isinstance(sections, dict) or not scope.binding["automaticAtStart"] or scope.binding["source"] == "unavailable":
        return ""
    entries = {}
    for key, _, _ in LONG_TERM_SECTIONS:
        view = sections.get(key)
        if view is None or (isinstance(view, dict) and view.get("status") == "missing"):
            continue
        if not isinstance(view, dict) or view.get("status", "ok") != "ok":
            return ""
        if view.get("partial") is True or view.get("truncated") is True:
            continue
        body = view.get("content")
        if (not isinstance(body, str) or not isinstance(view.get("continuation", {}), dict)
                or view.get("partial", False) is not False or view.get("truncated", False) is not False
                or type(view.get("original_length", 0)) is not int
                or view.get("original_length", len(body)) != len(body)):
            return ""
        if key == "user_items":
            entries[key] = [entry.strip() for entry in _LEGACY_HEADER.split(body)]
        elif body.startswith("<mem>") and body.endswith("</mem>"):
            entries[key] = re.split(r"</mem>\s*<mem>", body[5:-6])
        else:
            entries[key] = [body]
    return format_long_term(entries, max_chars)

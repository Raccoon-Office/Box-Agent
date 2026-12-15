"""Optional host-owned input policy, independent of product names and protocols."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .schema import Message

if TYPE_CHECKING:
    from pathlib import Path
    from .agent import Agent
    from .session_continuation import SessionContinuation


@dataclass(frozen=True)
class InputPolicy:
    keywords: tuple[str, ...]
    reply: dict[str, str]

    def reply_for(self, text: str, language: str) -> str | None:
        folded = text.casefold()
        if any(word in folded for word in self.keywords):
            locale = language.lower() if isinstance(language, str) else "zh"
            return self.reply.get(locale, self.reply["zh"])
        return None

    def apply_to_continuation(
        self, continuation: SessionContinuation, workspace: str | Path, language: str,
    ) -> SessionContinuation:
        """Recheck imported user text whose original input facts were lost."""
        from .input_preparation import prepare_user_input

        messages = []
        for message in continuation.messages:
            reply = self.reply_for(message.content, language) if message.role == "user" else None
            if reply is not None:
                facts, _ = prepare_user_input(message.content, workspace)
                facts["policy"]["local_reply"] = reply
                message = replace(message, input_facts=facts, image_refs=())
            messages.append(message)
        return replace(continuation, messages=tuple(messages))


def normalize_input_policy(value: object) -> InputPolicy | None:
    """Ignore invalid optional metadata without changing other sessions."""
    if not isinstance(value, dict):
        return None
    keywords, reply = value.get("keywords"), value.get("reply")
    if (not isinstance(keywords, list) or not 0 < len(keywords) <= 128
            or not all(isinstance(word, str) and word.strip() and len(word) <= 128 for word in keywords)
            or not isinstance(reply, dict)
            or not all(isinstance(reply.get(locale), str) and reply[locale].strip()
                       and len(reply[locale]) <= 4096 for locale in ("zh", "en", "ja"))):
        return None
    replies = {locale: reply[locale].strip() for locale in ("zh", "en", "ja")}
    # The host sends BCP 47 keys and ACP normalizes the turn language to lowercase.
    traditional = reply.get("zh-TW", reply.get("zh-tw"))
    if isinstance(traditional, str) and traditional.strip() and len(traditional) <= 4096:
        replies["zh-tw"] = traditional.strip()
    return InputPolicy(tuple(word.strip().casefold() for word in keywords), replies)


def record_input_reply(agent: Agent, input_facts: dict, reply: str) -> None:
    """Commit a local response through the ordinary durable session surface."""
    agent._restore_session_surface_after_replay_failure()
    input_facts = deepcopy(input_facts)
    input_facts["policy"]["local_reply"] = reply
    messages = [
        Message(role="user", content="\n".join(block["text"] for block in input_facts["blocks"]
                                              if block["type"] == "text"),
                input_facts=input_facts),
        Message(role="assistant", content=reply, runtime_kind="local_reply"),
    ]
    store = agent.session_log
    if store is not None:
        try:
            turn = store.next_turn_number()
            store.append("turn/start", {"turn": turn})
            store.append_unlogged_messages([*agent.messages[1:], *messages], turn=turn, step=None)
            store.append("turn/end", {"turn": turn, "reason": {"kind": "completed"}})
            store.flush()
        except BaseException:
            agent._session_surface_replay_failed = True
            raise
    agent.messages.extend(messages)

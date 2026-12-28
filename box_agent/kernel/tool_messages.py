"""Kernel ownership of final tool replies and the durable call record."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any

from ..correction import CORRECTION_NOTICE_PREFIX
from ..events import ToolCallResult
from ..schema import Message, ToolCall

if TYPE_CHECKING:
    from .ports import SessionStorePort, ToolResultBudgetOutcomePort, ToolResultStorePort
    from ..tools.base import Tool
    from ..tools.engine.call_contracts import ToolCallRecord


def session_log_messages(messages: list[Message]) -> list[Message]:
    """Use the same durable conversation at request, response and tool commits."""
    return messages[1:] if messages and messages[0].role == "system" else messages


class ToolMessageCommitter:
    def __init__(self, messages: list[Message], session_log: SessionStorePort | None, turn: int | None,
                 image_context=None):
        self.messages = messages
        self.session_log = session_log
        self.turn = turn
        self._parallel_calls_pending = False
        self._image_followups_pending = False
        self.image_context = image_context

    def record_call(self, call: ToolCallRecord, step: int) -> None:
        if self.session_log is None or self.turn is None:
            return
        data = {
            "turn": self.turn, "step": step, "callId": call.call_id,
            "name": call.name, "arguments": call.arguments,
        }
        if call.tool_id is not None:
            data["tool_id"] = call.tool_id
        if call.server_name is not None:
            data["server_name"] = call.server_name
        self.session_log.append("tool/call", data)
        if call.parallel:
            self._parallel_calls_pending = True
        else:
            # Serial calls flush immediately; the parallel batch flushes once
            # after all calls are recorded and before starting any of them.
            self.session_log.flush()

    def flush_calls(self) -> None:
        if self._parallel_calls_pending and self.session_log is not None:
            self.session_log.flush()
            self._parallel_calls_pending = False

    def apply_fresh_budget(
        self, storage: ToolResultStorePort, *, tools: dict[str, Tool], session_id: str, step: int,
    ) -> ToolResultBudgetOutcomePort:
        """Commit budget edits from a working copy before the next request."""
        proposed = self.messages.copy()
        outcome = storage.enforce_fresh_budget(proposed, tools=tools, session_id=session_id)
        edits = [
            (index, new) for index, (old, new) in enumerate(zip(self.messages, proposed, strict=True))
            if old is not new
        ]
        if edits and self.session_log is not None and self.turn is not None:
            # A direct SDK caller may supply history that has never been checkpointed.
            self.session_log.append_unlogged_messages(
                session_log_messages(self.messages), turn=self.turn, step=step,
            )
        metadata = getattr(outcome, "edits", {})
        for index, message in edits:
            self.replace_result(index, message, step=step,
                                edit=metadata.get(index, {"reason": "tool_result_budget"}))
        return outcome

    def replace_result(self, index: int, message: Message, *, step: int, edit: dict[str, Any]) -> None:
        """Publish a replacement to live history after the durable write succeeds."""
        original = self.messages[index]
        if (original.role != "tool" or message.role != "tool"
                or original.tool_call_id != message.tool_call_id or original.name != message.name):
            raise ValueError("tool result budget changed the identity of a message")
        if self.session_log is not None and self.turn is not None:
            replace_one = getattr(self.session_log, "replace_surface_message", None)
            if callable(replace_one):
                surface_index = index - (1 if self.messages[0].role == "system" else 0)
                replace_one(surface_index, message, turn=self.turn, step=step, edit=edit)
            else:
                updated = self.messages.copy()
                updated[index] = message
                self.session_log.replace_surface(session_log_messages(updated), turn=self.turn, step=step)
            self.session_log.flush()
        self.messages[index] = message

    def commit_result(self, message: Message, event: ToolCallResult, step: int) -> None:
        if self.image_context is not None and event.image_content:
            native = (event.tool_name in {"inspect_images", "run_code"} and event.image_context_eligible
                      and event.image_source in {"image_inspect", "mixed"})
            refs = self.image_context.register(message, event.image_content,
                                               source=event.image_source or "tool",
                                               eligible=event.image_context_eligible, anchored=native)
            if native and any(ref.get("anchored") for ref in refs):
                # Non-inspection images use the ordinary session overlay. Only
                # canonical blocks may enter durable followups and provider input.
                references = iter(refs)
                followup = []
                for block in event.image_content:
                    if block.get("type") == "input_image":
                        ref = next(references)
                        if ref.get("anchored"):
                            followup.append({"type": "input_image_reference", "imageId": ref["imageId"]})
                    elif block.get("type") == "text" and (
                        event.image_source != "mixed" or block.get("_image_source") == "image_inspect"
                    ):
                        followup.append({"type": "text", "text": block["text"]})
                message.image_followup = followup
                self._image_followups_pending = True
        self.messages.append(message)
        if self._image_followups_pending:
            start = len(self.messages) - 1
            while start > 0 and self.messages[start - 1].role == "tool":
                start -= 1
            if start and len(self.messages[start - 1].tool_calls or ()) == len(self.messages) - start:
                _restore_image_followups(self.messages, start, len(self.messages))
                self._image_followups_pending = False
        if self.session_log is None or self.turn is None:
            return
        metadata = {
            "success": event.success, "content": event.content,
            "error": event.error, "rawOutput": event.raw_output,
            "policyDecision": event.policy_decision,
        }
        if event.tool_id is not None:
            metadata["tool_id"] = event.tool_id
        if event.server_name is not None:
            metadata["server_name"] = event.server_name
        self.session_log.append_unlogged_messages(
            session_log_messages(self.messages), turn=self.turn, step=step,
            tool_result_metadata={event.tool_call_id: metadata},
        )
        if event.image_content:
            self.session_log.flush()


_LEGACY_INTERRUPTED_TOOL_STUB = (
    "[Tool execution interrupted — no result available. "
    "The previous run was terminated before this tool produced output.]"
)
_INTERRUPTED_TOOL_STUB = (
    "[Tool execution interrupted — no result recorded. "
    "The tool may have taken effect. Verify its state before retrying.]"
)


class InvalidToolHistory(ValueError):
    """The history cannot be sent with unambiguous tool call/result pairs."""


def valid_tool_call_ids(calls: Sequence[ToolCall]) -> bool:
    ids = {call.id for call in calls}
    return len(ids) == len(calls) and all(call_id.strip() for call_id in ids)


def _is_inspection_followup(message: Message) -> bool:
    return message.role == "user" and message.source == "runtime" and message.name == "inspect_images"


def tool_message_groups(messages: Sequence[Message], start: int = 0) -> Iterator[range]:
    """Yield atomic history groups, requiring one contiguous result per call."""
    index = start
    while index < len(messages):
        message = messages[index]
        if message.role == "tool":
            raise InvalidToolHistory(f"Unexpected tool result at message {index}")
        calls = message.tool_calls or ()
        end = index + 1
        if calls:
            if message.role != "assistant" or not valid_tool_call_ids(calls):
                raise InvalidToolHistory(f"Invalid tool calls at message {index}")
            pending = {call.id for call in calls}
            while pending and end < len(messages) and messages[end].role == "tool":
                call_id = messages[end].tool_call_id
                if call_id not in pending:
                    raise InvalidToolHistory(f"Unmatched or duplicate tool result at message {end}")
                pending.remove(call_id)
                end += 1
            if pending:
                raise InvalidToolHistory(f"Missing tool results for message {index}")
            # A compaction cut must keep an inspection's question and pixels
            # with the batch that produced them.
            while end < len(messages) and _is_inspection_followup(messages[end]):
                end += 1
        yield range(index, end)
        index = end


def validate_tool_history(messages: Sequence[Message]) -> None:
    for _ in tool_message_groups(messages):
        pass


def _legacy_correction_notice(message: Message) -> bool:
    return (
        message.role == "user" and message.source == "runtime"
        and isinstance(message.content, str) and message.content.startswith(CORRECTION_NOTICE_PREFIX)
        and "with memory_write_correction and this verification_id." in message.content
        and "Evidence data: " in message.content
    )


def is_interrupted_tool_reply(message: Message) -> bool:
    return message.role == "tool" and message.content in (_INTERRUPTED_TOOL_STUB, _LEGACY_INTERRUPTED_TOOL_STUB)


def _restore_image_followups(messages: list[Message], start: int, end: int) -> None:
    """Close the entire tool batch before inserting its durable image messages."""
    insert = end
    recorded = set()
    while insert < len(messages) and _is_inspection_followup(messages[insert]):
        recorded.add(messages[insert].tool_call_id)
        insert += 1
    missing = [
        Message(role="user", source="runtime", name="inspect_images", tool_call_id=reply.tool_call_id,
                content=reply.image_followup)
        for reply in messages[start:end] if reply.image_followup and reply.tool_call_id not in recorded
    ]
    messages[insert:insert] = missing


def _repair_tool_batch(messages: list[Message], index: int, *, fill_missing: bool) -> tuple[int, int]:
    calls = messages[index].tool_calls or ()
    end = index + 1
    if not valid_tool_call_ids(calls):
        return end, 0
    expected = {call.id for call in calls}
    results: dict[str, Message] = {}
    while end < len(messages):
        result = messages[end]
        if _legacy_correction_notice(result):
            # Old runtimes persisted an ephemeral receipt inside the batch.
            end += 1
            continue
        call_id = result.tool_call_id
        if result.role != "tool" or call_id not in expected:
            break
        previous = results.get(call_id)
        if previous is None or is_interrupted_tool_reply(previous):
            results[call_id] = result
        elif not is_interrupted_tool_reply(result):
            # Two real outcomes for one ID are ambiguous. Leave the second
            # result for strict validation rather than guessing which to keep.
            break
        end += 1

    replies = list(results.values())
    if fill_missing:
        replies.extend(
            Message(role="tool", content=_INTERRUPTED_TOOL_STUB,
                    tool_call_id=call.id, name=call.function.name)
            for call in calls if call.id not in results
        )
    messages[index + 1:end] = replies
    if len(replies) == len(calls):
        _restore_image_followups(messages, index + 1, index + 1 + len(replies))
    return index + 1 + len(replies), len(replies) - len(results)


def _sanitize_dangling_tool_calls(messages: list[Message], *, fill_missing: bool = True) -> int:
    """Repair interrupted batches and the known legacy correction notice."""
    synthesized = 0
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.role == "assistant" and message.tool_calls:
            index, added = _repair_tool_batch(messages, index, fill_missing=fill_missing)
            synthesized += added
        else:
            index += 1
    return synthesized


def _cleanup_incomplete_messages(messages: list[Message]) -> int:
    """Close an interrupted tool batch or remove an empty assistant message."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.role != "assistant":
            continue
        if message.tool_calls:
            _repair_tool_batch(messages, index, fill_missing=True)
        elif not message.content and not message.thinking:
            del messages[index]
            return 1
        break
    return 0

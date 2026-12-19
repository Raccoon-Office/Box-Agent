"""Build an optional, independently replayable CloudService log candidate."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from pathlib import Path

from ..session_log import SessionLog
from ..session_projection import SessionProjection
from .contracts import Json


_ANSWER = ("request/header", "request/context", "assistant/message", "step/end", "turn/end")
_SUPPORTED = frozenset(_ANSWER) | {
    "turn/start", "step/start", "session/end-seed", "input/contract", "tools/contract", "user/message",
    "compaction/start", "compaction/end",
}


def _covered_messages(events: list[Json]) -> set[int]:
    """Only accept closed format-2 prefix summaries over plain messages."""
    surface: list[int] = []
    covered: set[int] = set()
    turn = None
    step = None
    cut = None
    summarizing = False
    replaced = False
    for seq, event in enumerate(events):
        kind, data = event["type"], event["data"]
        if kind not in _SUPPORTED or type(event["seq"]) is not int or event["seq"] != seq:
            return set()
        if (("surfaceOp" in event or "sourceEventSeqs" in event)
                and kind not in ("user/message", "assistant/message")):
            return set()
        if kind == "turn/start":
            if turn is not None or type(data.get("turn")) is not int:
                return set()
            turn = data["turn"]
        elif kind == "step/start":
            if turn is None or data["turn"] != turn or step is not None or type(data["step"]) is not int:
                return set()
            step = data["step"]
        elif kind == "step/end":
            if step is None or data["turn"] != turn or data["step"] != step:
                return set()
            step = None
        elif kind == "turn/end":
            if (turn is None or data["turn"] != turn or step is not None or summarizing
                    or "undispatchedHeaderSeq" in data or data["reason"]["kind"] != "completed"):
                return set()
            turn = None
        elif kind == "compaction/start":
            if summarizing or data["format"] != 2 or turn is None or data["turn"] != turn:
                return set()
            summarizing, replaced = True, False
        elif kind == "compaction/end":
            if (not summarizing or not replaced or data["format"] != 2 or data["mode"] != "summary"
                    or data["turn"] != turn or data.get("cutSeq") != cut
                    or data.get("error") or data.get("headTruncated") or data.get("summaryOmitted")):
                return set()
            summarizing = False
        elif kind in ("user/message", "assistant/message"):
            message = data if kind == "user/message" else data["message"]
            if (message.get("tool_calls") or message.get("omitted_ranges") or data.get("images")
                    or data.get("runtimeInputReceipts")):
                return set()
            if event["surfaceOp"] == "append" and "sourceEventSeqs" not in event:
                surface.append(seq)
                continue
            sources = event["sourceEventSeqs"]
            if (not summarizing or replaced or kind != "user/message" or message.get("source") != "runtime"
                    or message.get("compaction_node") != "summary_head"
                    or not sources or sources != surface[:len(sources)]
                    or event["surfaceOp"] != {"op": "replace", "start": sources[0], "end": sources[-1]}):
                return set()
            covered.update(sources)
            cut = surface[len(sources)] if len(sources) < len(surface) else None
            surface[:len(sources)] = [seq]
            replaced = True
    return covered if turn is None and not summarizing else set()


def _discardable(events: list[Json], covered: set[int]) -> set[int]:
    # Leave messages, original input facts, model rounds and turn boundaries
    # intact. Only discard request traces inside a complete one-step answer.
    discard = set()
    for seq in covered:
        if events[seq]["type"] != "assistant/message" or seq < 4:
            continue
        group = events[seq - 2:seq + 3]
        if tuple(item["type"] for item in group) != _ANSWER:
            continue
        turn = group[0]["data"]["turn"]
        if (any(item["data"].get("turn") != turn for item in group)
                or any(item["data"].get("step") != 1 for item in group[:-1])):
            continue
        context = group[1]["data"]
        if context.get("skillReferences") or context.get("inputContext") or context.get("reactiveRetry"):
            continue
        discard.update((seq - 2, seq - 1))
        # Other events (e.g. compaction) may also fall within the step.
        start = events[seq - 3]
        if start["type"] == "step/start" and start["data"] == {"turn": turn, "step": 1}:
            discard.update((seq - 3, seq + 1))
    return discard


def _rewrite(events: list[Json], discard: set[int]) -> list[Json]:
    result: list[Json] = []
    positions: dict[int, int] = {}
    for seq, event in enumerate(events):
        if seq in discard:
            continue
        item = deepcopy(event)
        if "sourceEventSeqs" in item:
            sources = [positions[n] for n in item["sourceEventSeqs"]]
            item["sourceEventSeqs"] = sources
            item["surfaceOp"].update(start=sources[0], end=sources[-1])
        if item["type"] == "compaction/end":
            data = item["data"]
            if data.get("cutSeq") is not None:
                data["cutSeq"] = positions[data["cutSeq"]]
            if data.get("summaryInput") is not None:
                start, end = data["summaryInput"]
                data["summaryInput"] = [positions[start], positions[end]]
        item["seq"] = len(result)
        if item["type"] in ("user/message", "assistant/message"):
            positions[seq] = item["seq"]
        result.append(item)
    return result


def _projection(events: list[Json]) -> SessionProjection:
    # SessionLog interns request headers in place. Never mutate the source.
    rows = [dict(e, data=dict(e["data"])) if e["type"] == "request/header" else e for e in events]
    with closing(SessionLog(Path("session.jsonl"), {}, rows, None, None, commit_events=lambda *_: None)) as log:
        return log.replay()


def compact_events(events: list[Json]) -> list[Json] | None:
    """Return a smaller candidate or None. The caller fences publication and
    excludes unfinished Runs, pending dependencies and pinned old positions.
    """
    try:
        discard = _discardable(events, _covered_messages(events))
        if not discard:
            return None
        candidate = _rewrite(events, discard)
        if _projection(events) == _projection(candidate):
            return candidate
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        # Corrupt or unsupported input stays on the ordinary recovery path.
        return None
    return None

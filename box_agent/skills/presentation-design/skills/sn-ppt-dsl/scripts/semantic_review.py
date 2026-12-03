"""Recover a content-review report from the current host's read-only sub-agent receipt."""

from collections.abc import Iterator
import json
from pathlib import Path
import re

import review_trace


_IDENTITY_FIELDS = ("session_id", "acp_session_id", "turn_id")
_MISSING_RECEIPT = (
    "independent review JSON must match the completed read-only sub_agent response in this active host turn"
)
_TOOL_MARKUP = re.compile(r"<\s*/?\s*(?:tool_calls?|function(?:_calls?)?)(?=[\s=/>]|$)", re.IGNORECASE)
_FENCE = re.compile(r"^[ \t]*(`{3,})([^`\r\n]*)\r?$", re.MULTILINE)
_STRUCTURAL_TOKEN = re.compile(r'"(?:[^"\\]|\\[\s\S])*"|`[^`\r\n]*`|[{}\[\]]')
_OBJECT_START = re.compile(r'\{\s*(?:"|\})')
_CLOSING = {"{": "}", "[": "]"}


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


_DECODER = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_reject_constant)


def _objects_in_prose(text: str) -> Iterator[dict]:
    """Recover object spans without treating a nested object as a report."""
    closing: list[str] = []
    start = 0
    for match in _STRUCTURAL_TOKEN.finditer(text):
        token = match[0]
        if token in _CLOSING:
            if not closing:
                start = match.start()
            closing.append(_CLOSING[token])
        elif token in ("}", "]"):
            if not closing or token != closing.pop():
                raise ValueError("unbalanced JSON delimiters")
            if not closing and _OBJECT_START.match(text, start):
                yield _DECODER.decode(text[start:match.end()])
    if closing:
        raise ValueError("unfinished JSON value")


def _response_values(text: str) -> Iterator[object]:
    start = 0
    fences = iter(_FENCE.finditer(text))
    for opening in fences:
        yield from _objects_in_prose(text[start:opening.start()])
        closing = next((marker for marker in fences
                        if len(marker[1]) >= len(opening[1]) and not marker[2].strip()), None)
        if closing is None:
            raise ValueError("unfinished Markdown fence")
        if opening[2].strip().casefold() in {"", "json"}:
            yield _DECODER.decode(text[opening.end():closing.start()].strip())
        start = closing.end()
    yield from _objects_in_prose(text[start:])


def _finding_is_complete(finding: object) -> bool:
    return (
        isinstance(finding, dict)
        and type(finding.get("page")) is int
        and finding["page"] > 0
        and all(isinstance(value := finding.get(key), str) and value.strip()
                for key in ("problem", "source", "correction"))
    )


def _report_from_content(content: object, review_id: str) -> dict | None:
    if not isinstance(content, str) or not content.strip():
        return None
    if _TOOL_MARKUP.search(content):
        return None
    try:
        matching = [value for value in _response_values(content)
                    if isinstance(value, dict) and value.get("review_id") == review_id]
    except (ValueError, RecursionError):
        return None
    if len(matching) != 1:
        return None
    report = matching[0]
    decision, findings = report.get("decision"), report.get("findings")
    if not isinstance(findings, list) or decision not in ("pass", "fix"):
        return None
    if decision == "pass":
        return report if not findings else None
    return report if findings and all(map(_finding_is_complete, findings)) else None


def _is_native_sub_agent(data: dict) -> bool:
    return data.get("tool_name") == "sub_agent" and data.get("server_name") is None


def _expected_bundle_specs(deck: Path) -> list[tuple[Path, str | None]]:
    deck_root = deck.resolve()
    snap = deck_root / "qa" / "semantic-review-snapshot.json"
    if snap.is_file():
        try:
            data = json.loads(snap.read_text(encoding="utf-8"))
            rel_files = data.get("bundle_files")
            hashes = data.get("bundle_file_hashes") if isinstance(data.get("bundle_file_hashes"), dict) else {}
            if not hashes and isinstance(data.get("bundle_sha256"), str):
                hashes = {"qa/semantic-review-bundle.json": data["bundle_sha256"]}
            if isinstance(rel_files, list) and rel_files and all(isinstance(r, str) and r for r in rel_files):
                resolved = [(deck_root / r).resolve() for r in rel_files]
                if all(p.is_relative_to(deck_root) for p in resolved):
                    return [(p, hashes.get(r) if isinstance(hashes.get(r), str) else None) for r, p in zip(rel_files, resolved)]
            primary = (deck_root / "qa" / "semantic-review-bundle.json").resolve()
            exp_h = hashes.get("qa/semantic-review-bundle.json")
            return [(primary, exp_h if isinstance(exp_h, str) else None)]
        except (OSError, RuntimeError, ValueError):
            pass
    return [((deck_root / "qa" / "semantic-review-bundle.json").resolve(), None)]


def _consumed_files_match(data: dict, expected_specs: list[tuple[Path, str | None]]) -> bool:
    raw = data.get("raw_output")
    if raw is None:
        return True
    if not isinstance(raw, dict):
        return False
    if "consumed_files" not in raw:
        return True
    consumed = raw.get("consumed_files")
    if not isinstance(consumed, list) or len(consumed) != len(expected_specs):
        return False
    for got, (exp_path, exp_sha) in zip(consumed, expected_specs):
        if not isinstance(got, dict):
            return False
        raw_p = got.get("resolved_path") or got.get("path")
        if not isinstance(raw_p, str):
            return False
        try:
            if Path(raw_p).resolve() != exp_path:
                return False
        except (OSError, RuntimeError, ValueError):
            return False
        got_sha = got.get("sha256")
        if exp_sha is not None and got_sha != exp_sha:
            return False
    return True


def _is_valid_turn_bundle_files(deck: Path, files: object) -> bool:
    if not isinstance(files, list) or not files or len(files) > 32 or not all(isinstance(f, str) for f in files):
        return False
    qa_dir = (deck / "qa").resolve()
    expected_primary = (qa_dir / "semantic-review-bundle.json").resolve()
    try:
        resolved = []
        for raw in files:
            p = Path(raw)
            if not p.is_absolute():
                return False
            resolved.append(p.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    if resolved[0] != expected_primary:
        return False
    for extra in resolved[1:]:
        if extra.parent != qa_dir or not re.fullmatch(r"semantic-review-source-\d{2}\.json", extra.name):
            return False
    return len(set(resolved)) == len(resolved)


def _is_review_request(data: dict, expected_files: list[Path], review_id: str) -> bool:
    if not _is_native_sub_agent(data) or data.get("allowed_to_execute") is False:
        return False
    args = data.get("arguments")
    if not isinstance(args, dict) or args.get("required_tools") != ["read_file"]:
        return False
    task, files = args.get("task"), args.get("files")
    if not isinstance(task, str) or review_id not in task:
        return False
    if not isinstance(files, list) or len(files) != len(expected_files) or not all(isinstance(f, str) for f in files):
        return False
    try:
        resolved = []
        for raw in files:
            requested = Path(raw)
            if not requested.is_absolute():
                return False
            resolved.append(requested.resolve())
        return resolved == expected_files
    except (OSError, RuntimeError, ValueError):
        return False


def latest_host_report(deck: Path, review_id: str) -> dict:
    """Return the latest complete pass or fix report in the active host turn."""
    if not isinstance(review_id, str) or not review_id.strip():
        raise ValueError(_MISSING_RECEIPT)
    identity = review_trace.active_user_request(deck / "presentation.pptx")
    expected_specs = _expected_bundle_specs(deck)
    expected_files = [p for p, _ in expected_specs]
    pending: set[str] = set()
    latest = None
    with review_trace._trace_path().open(encoding="utf-8") as stream:
        for line in stream:
            if not line.endswith("\n"):
                break  # The host may still be appending this record.
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("schema_version") != "box-agent-session-trace/v1":
                continue
            if any(event.get(key) != identity[key] for key in _IDENTITY_FIELDS):
                continue
            kind = event.get("event")
            if kind == "turn.end":
                raise ValueError(_MISSING_RECEIPT)
            call_id, data = event.get("tool_call_id"), event.get("data")
            if not isinstance(call_id, str) or not call_id or not isinstance(data, dict):
                continue
            if kind == "tool.request":
                pending.discard(call_id)
                if _is_review_request(data, expected_files, review_id):
                    pending.add(call_id)
            elif kind == "tool.response" and call_id in pending:
                pending.remove(call_id)
                if (_is_native_sub_agent(data) and data.get("success") is True
                        and _consumed_files_match(data, expected_specs)):
                    candidate = _report_from_content(data.get("content"), review_id)
                    if candidate is not None:
                        latest = candidate
    if latest is None:
        raise ValueError(_MISSING_RECEIPT)
    return latest


def completed_turn_reviews(deck: Path) -> list[dict]:
    """Return ordered distinct completed native read-only sub_agent review reports in this active host turn."""
    identity = review_trace.active_user_request(deck / "presentation.pptx")
    pending: dict[str, str] = {}
    by_rid: dict[str, dict] = {}
    order: list[str] = []
    with review_trace._trace_path().open(encoding="utf-8") as stream:
        for line in stream:
            if not line.endswith("\n"):
                break
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("schema_version") != "box-agent-session-trace/v1":
                continue
            if any(event.get(key) != identity[key] for key in _IDENTITY_FIELDS):
                continue
            kind = event.get("event")
            if kind == "turn.end":
                return []
            call_id, data = event.get("tool_call_id"), event.get("data")
            if not isinstance(call_id, str) or not call_id or not isinstance(data, dict):
                continue
            if kind == "tool.request":
                pending.pop(call_id, None)
                if not _is_native_sub_agent(data) or data.get("allowed_to_execute") is False:
                    continue
                args = data.get("arguments")
                if not isinstance(args, dict) or args.get("required_tools") != ["read_file"]:
                    continue
                task, files = args.get("task"), args.get("files")
                if not isinstance(task, str) or not task.strip() or not _is_valid_turn_bundle_files(deck, files):
                    continue
                pending[call_id] = task
            elif kind == "tool.response" and call_id in pending:
                req_task = pending.pop(call_id)
                content = data.get("content")
                if not (_is_native_sub_agent(data) and data.get("success") is True and isinstance(content, str) and content.strip()):
                    continue
                if _TOOL_MARKUP.search(content):
                    continue
                try:
                    objs = [v for v in _response_values(content) if isinstance(v, dict) and isinstance(v.get("review_id"), str) and re.fullmatch(r"[0-9a-f]{64}", v["review_id"]) and v["review_id"] in req_task]
                except (ValueError, RecursionError):
                    continue
                rids = {v["review_id"] for v in objs}
                if len(rids) != 1:
                    continue
                rid = next(iter(rids))
                parsed = _report_from_content(content, rid)
                if parsed is not None:
                    if rid not in by_rid:
                        order.append(rid)
                    by_rid[rid] = parsed
    return [by_rid[rid] for rid in order]


def completed_turn_review_ids(deck: Path) -> list[str]:
    """Return ordered distinct review_ids with valid completed native read-only sub_agent receipts in this active host turn."""
    return [row["review_id"] for row in completed_turn_reviews(deck)]


def require_host_report(deck: Path, report: dict) -> str:
    """Verify a supplied review against the current host receipt when a host trace is active."""
    if not review_trace.host_semantic_review(deck / "presentation.pptx"):
        return "manual"
    if not isinstance(report, dict) or latest_host_report(deck, report.get("review_id")) != report:
        raise ValueError(_MISSING_RECEIPT)
    return "host_sub_agent_trace"

"""Match a preview image to a native tool result consumed by the current ACP session."""

import json
import os
from pathlib import Path
from hashlib import sha256


def automatic_review(pptx: Path) -> bool:
    if os.environ.get("BOX_AGENT_VISUAL_REVIEW_MODE") != "automatic":
        return False
    from recipes import semantic_authoring_required

    return semantic_authoring_required(pptx.parent)


def host_trace_configured() -> bool:
    mode = os.environ.get("BOX_AGENT_VISUAL_REVIEW_MODE", "").strip()
    if mode == "manual":
        return False
    if mode == "automatic":
        return True
    return bool(os.environ.get("BOX_AGENT_SESSION_TRACE_FILE", "").strip())


def host_semantic_review(pptx: Path) -> bool:
    if automatic_review(pptx):
        return True
    if not host_trace_configured():
        return False
    from recipes import semantic_authoring_required

    return semantic_authoring_required(pptx.parent)


def _trace_path() -> Path:
    configured_dir = Path(os.environ.get("BOX_AGENT_SESSION_TRACE_DIR", ""))
    configured_file = Path(os.environ.get("BOX_AGENT_SESSION_TRACE_FILE", ""))
    if (not configured_dir.is_absolute() or not configured_file.is_absolute()
            or configured_file.is_symlink() or not configured_file.is_file()
            or configured_file.resolve().parent != configured_dir.resolve()):
        raise ValueError("自动审阅缺少 runner 配置的当前会话看图轨迹")
    return configured_file.resolve()


def _image_key(image: dict) -> tuple:
    return (image.get("sha256"), image.get("source_bytes"), image.get("width"), image.get("height"))


def active_user_request(pptx: Path) -> dict:
    """Anchor a requested edit to one active host turn, never to an actor-supplied ID."""
    trace_path = _trace_path()
    identity = None
    active_workspace = None
    active = None
    with trace_path.open(encoding="utf-8") as trace:
        for line in trace:
            if not line.endswith("\n"):
                break
            event = json.loads(line)
            if event.get("schema_version") != "box-agent-session-trace/v1":
                continue
            key = (event.get("session_id"), event.get("acp_session_id"))
            data = event.get("data", {})
            kind = event.get("event")
            if kind == "session.start":
                workspace = Path(data.get("workspace", ""))
                if (not all(key) or not workspace.is_absolute()
                        or not pptx.resolve().is_relative_to(workspace.resolve())
                        or trace_path.is_relative_to(workspace.resolve())):
                    raise ValueError("编辑事务需要与当前工作区匹配的单个宿主会话")
                resolved_ws = workspace.resolve()
                if identity is not None:
                    if key[0] != identity[0] or resolved_ws != active_workspace:
                        raise ValueError("编辑事务需要与当前工作区匹配的单个宿主会话")
                    active = None
                active_workspace = resolved_ws
                identity = key
            elif identity is None or key != identity:
                continue
            elif kind == "turn.input":
                if active is not None:
                    raise ValueError("编辑事务存在未结束的并发用户请求")
                active = {"turn_id": event.get("turn_id"), "data": data,
                          "input_event_sha256": sha256(line.encode("utf-8")).hexdigest()}
            elif kind == "turn.end" and active is not None and event.get("turn_id") == active["turn_id"]:
                active = None
    if active is None:
        raise ValueError("编辑事务需要尚在处理中的真实用户请求")
    data, turn = active["data"], active["turn_id"]
    prompt = data.get("prompt")
    texts = [block.get("text") for block in prompt
             if isinstance(block, dict) and block.get("type") == "text"] if isinstance(prompt, list) else []
    if (not texts or any(not isinstance(text, str) for text in texts) or not any(text.strip() for text in texts)
            or not isinstance(turn, str) or not turn or not data.get("task_id")):
        raise ValueError("编辑事务缺少宿主记录的用户请求")
    request_hash = sha256(json.dumps(texts, ensure_ascii=False).encode("utf-8")).hexdigest()
    scope = sha256(json.dumps([*identity, turn]).encode()).hexdigest()
    return {"id": scope, "session_id": identity[0], "acp_session_id": identity[1],
            "turn_id": turn, "request_sha256": request_hash,
            "input_event_sha256": active["input_event_sha256"], "provenance": "host_trace"}


def _request_images(data: dict):
    for message in data.get("messages", []):
        blocks = message.get("content")
        if message.get("role") == "user" and message.get("source") == "runtime" and isinstance(blocks, list):
            for image in blocks:
                if image.get("type") == "input_image" and image.get("redacted") is True:
                    yield _image_key(image)


def delivered_images(pptx: Path, expected: dict[Path, str]) -> set[Path]:
    """Use metadata only. A successful tool receipt alone does not prove delivery."""
    trace_path = _trace_path()
    workspace = None
    session = None
    receipts = {}
    requests = {}
    delivered = set()
    with trace_path.open(encoding="utf-8") as trace:
        for line in trace:
            if not line.endswith("\n"):
                break  # Active trace writer may still be appending the final event.
            event = json.loads(line)
            if event.get("schema_version") != "box-agent-session-trace/v1":
                continue
            data = event.get("data", {})
            kind = event.get("event")
            identity = (event.get("session_id"), event.get("acp_session_id"))
            if kind == "session.start":
                if not all(identity):
                    raise ValueError("自动审阅轨迹必须对应单个 ACP 会话")
                source = Path(data.get("workspace", ""))
                resolved_source = source.resolve() if source.is_absolute() else None
                if (resolved_source is None or not pptx.is_relative_to(resolved_source)
                        or trace_path.is_relative_to(resolved_source)):
                    raise ValueError("自动审阅轨迹与当前任务工作区不匹配")
                if workspace is not None and (identity[0] != session[0] or resolved_source != workspace):
                    raise ValueError("自动审阅轨迹必须对应单个 ACP 会话")
                workspace = resolved_source
                session = identity
            elif workspace is None or identity != session:
                continue
            elif kind == "tool.response" and data.get("tool_name") == "inspect_images" and data.get("success") is True:
                raw = data.get("raw_output", {})
                if raw.get("type") != "image_inspection_native":
                    continue
                for image in raw.get("images", []):
                    path = (workspace / image.get("path", "")).resolve()
                    if (path in expected and image.get("sha256") == expected[path]
                            and image.get("source_bytes") == image.get("encoded_bytes") == path.stat().st_size):
                        receipts.setdefault(_image_key(image), set()).add(path)
            elif kind == "llm.request" and receipts and event.get("llm_call_id"):
                requests[event["llm_call_id"]] = {path for key in _request_images(data)
                                                    for path in receipts.get(key, ())}
            elif kind == "llm.response":
                received = requests.pop(event.get("llm_call_id"), set())
                if data.get("finish_reason") in {"stop", "tool_calls", "length"}:
                    delivered.update(received)
    return delivered

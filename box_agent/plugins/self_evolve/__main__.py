"""Self-evolution CLI using the native Python session and execution stream."""

import argparse
import asyncio
import dataclasses
import json
import os
from pathlib import Path
import sys
import time
import traceback
from uuid import uuid4

from box_agent.agent_session import AgentSession
from box_agent.config import Config
from box_agent.events import ContentEvent, DoneEvent, ErrorEvent, StepStart, ToolCallStart, ToolCallResult
from box_agent.llm.debug_logging import reset_llm_debug_sink, set_llm_debug_sink
from box_agent.logger import AgentLogger
from box_agent.session_context import HostBindings, SessionOptions
from box_agent.session_log import SessionLog, default_session_root
from box_agent.session_trace import SessionTraceWriter, traced_session_turn
from box_agent.tools.mcp_loader import cleanup_mcp_connections
from box_agent.tools.runtime import resolve_cli_shell_python

from .bootstrap import create_runtime
from .runtime import ExperienceRuntime


def encode(value):
    if dataclasses.is_dataclass(value):
        return {field.name: encode(getattr(value, field.name)) for field in dataclasses.fields(value)
                if field.name != "respond"}
    if hasattr(value, "model_dump"):
        return encode(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {str(key): encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [encode(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


async def pilot(args: argparse.Namespace) -> dict:
    started = time.monotonic()
    session_id = args.session_id or uuid4().hex
    directory = Path(args.record_dir).expanduser().resolve() if args.record_dir else None
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True)
    summary = {"entrypoint": "box_agent.plugins.self_evolve", "session_id": session_id,
               "ok": False, "completed": False, "runStatus": "error", "stop_reason": None,
               "stats": {"steps": 0, "tool_calls": 0, "tool_failures": 0}, "errors": []}

    def record(name: str, value: dict) -> None:
        if directory is not None:
            with (directory / name).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(encode(value), ensure_ascii=False) + "\n")

    def diagnostic(event: str, data: dict) -> None:
        record("diagnostics.jsonl", {"recorded_at": time.time(), "event": event, **data})

    session = application = log = experience = debug_token = None
    recording_env = {key: os.environ.get(key) for key in (
        "BOX_AGENT_LOG_FULL_PAYLOAD", "BOX_AGENT_LLM_DEBUG_FULL_PAYLOAD", "BOX_AGENT_LLM_DEBUG")}
    try:
        if directory is not None:
            os.environ.update({key: "1" for key in recording_env})
            debug_token = set_llm_debug_sink(lambda value: record("provider-wire.jsonl", value))
        config = Config.from_yaml(args.config) if args.config else Config.load()
        plugin = {**config.plugins.get("self_evolve", {}), "enabled": True, "mode": args.mode}
        if args.no_learn:
            plugin["learn"] = False
        if args.base_url:
            plugin["base_url"] = args.base_url
        if args.headers_env:
            plugin["headers_env"] = args.headers_env
        if args.state_dir:
            plugin["state_dir"] = str(Path(args.state_dir).expanduser().resolve())
        config.plugins["self_evolve"] = plugin
        config.agent.enable_memory = True
        if getattr(args, "memory_dir", None):
            config.agent.memory_dir = str(Path(args.memory_dir).expanduser().resolve())
        if not plugin.get("learn", True):
            config.agent.enable_memory_extraction = False
            config.agent.memory_maintainer_enabled = False
            config.agent.memory_promotion_proposal_enabled = False
        for name in ("tenant", "user"):
            value = getattr(args, name)
            if value is not None:
                setattr(config.agent, "memory_" + name + "_id", value)
        workspace = Path(args.workspace or config.agent.workspace_dir).expanduser().resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        application = create_runtime(learn=not args.no_learn)
        log_root = directory / "sessions" if directory else default_session_root()
        log = (SessionLog.open(log_root, session_id=session_id, cwd=workspace) if args.resume else
               SessionLog.create(log_root, session_id=session_id, cwd=workspace, origin="self-evolve-cli"))
        trace = SessionTraceWriter(session_id=session_id, acp_session_id="",
                                   trace_dir=directory / "traces" if directory else None,
                                   enabled=True if directory else None)
        logger = AgentLogger()
        if directory is not None:
            logger.log_dir = directory
        logger.start_new_run()
        session = await AgentSession.open(
            config=config,
            options=SessionOptions(
                workspace_dir=workspace, resume_session_log=args.resume,
                sandbox_mode=True, shell_python_path=resolve_cli_shell_python(),
            ),
            runtime=application,
            host=HostBindings(session_log=log, output=print, diagnostics=diagnostic))
        experience = session.plugin_session.activation.registry.require(ExperienceRuntime)
        summary.update(learn=experience.learn, mode=experience.config.mode,
                       scope=dataclasses.asdict(experience.scope), workspace=str(workspace),
                       session_log=str(log.path), trace=str(trace.file_path),
                       model=config.llm.model, provider=config.llm.provider,
                       native_max_steps=config.agent.max_steps,
                       context_token_limit=config.llm.context_token_limit,
                       memory_dir=config.agent.memory_dir,
                       memory_backend=config.agent.memory_backend_type,
                       tool_names=sorted(session.agent.tools))
        if directory is not None:
            if not args.resume:
                (directory / "initial-prompt.txt").write_text(args.prompt, encoding="utf-8")
                (directory / "system-prompt.txt").write_text(session.agent.system_prompt, encoding="utf-8")
        trace.write("session.start", data={**summary, "profile": "python"})
        user_message = args.prompt
        while True:
            pending_input = None
            summary["stop_reason"] = None
            session.agent.add_user_message(user_message)
            with traced_session_turn(trace, content=user_message) as turn:
                options = session.build_run_options(logger=logger, session_id=session_id,
                    turn_id=turn.turn_id, memory_turn_id=turn.turn_id, current_turn_text=user_message)
                async for event in session.run_events(options=options):
                    record("events.jsonl", {"recorded_at": time.time(), "turn_id": turn.turn_id,
                           "type": type(event).__name__, "data": encode(event)})
                    if isinstance(event, ContentEvent):
                        print(event.content, end="", flush=True)
                    elif isinstance(event, StepStart):
                        summary["stats"]["steps"] += 1
                    elif isinstance(event, ToolCallStart):
                        summary["stats"]["tool_calls"] += 1
                    elif isinstance(event, ToolCallResult):
                        summary["stats"]["tool_failures"] += int(not event.success)
                        payload = event.raw_output
                        if event.success and isinstance(payload, dict) and payload.get("type") in {
                            "user_decision_request", "user_input_request",
                        }:
                            pending_input = payload
                    elif isinstance(event, ErrorEvent):
                        summary["errors"].append({"code": event.error_code, "category": event.error_category})
                    elif isinstance(event, DoneEvent):
                        summary["stop_reason"] = turn.stop_reason = event.stop_reason.value
                        turn.content = event.final_content
                record("turns.jsonl", {"recorded_at": time.time(), "turn_id": turn.turn_id,
                       "user_message": user_message, "stop_reason": summary["stop_reason"],
                       "pending_input": pending_input})
            summary["pending_input"] = pending_input
            if (summary["errors"] or summary["stop_reason"] not in {"end_turn", "waiting_for_user"}
                    or not getattr(args, "auto_select_first", False) or not pending_input
                    or pending_input.get("type") != "user_decision_request"):
                break
            choices = pending_input.get("options") or []
            if not choices or not isinstance(choices[0], dict) or not choices[0].get("label"):
                break
            selected = choices[0]
            user_message = "选择第一项：" + selected["label"]
            record("user-interactions.jsonl", {"recorded_at": time.time(), "source": "auto_select_first",
                   "request": pending_input, "selected_option": selected, "user_message": user_message})
            summary["pending_input"] = None
    except (asyncio.CancelledError, KeyboardInterrupt):
        summary["stop_reason"] = "cancelled"
        raise
    except Exception as error:
        summary["errors"].append({"type": type(error).__name__})
        traceback.print_exc()
    finally:
        for resource in (session, application):
            if resource is not None:
                try:
                    await resource.aclose()
                except Exception as error:
                    summary["errors"].append({"cleanup": type(error).__name__})
        try:
            await cleanup_mcp_connections()
        except Exception as error:
            summary["errors"].append({"mcp_cleanup": type(error).__name__})
        try:
            if experience is not None and experience.store is not None:
                summary["learning_job_count"] = len(experience.store.jobs())
                summary["recall_initialized"] = experience.recall is not None
                summary["remote_calls"] = dict(experience.remote.counts) if experience.remote else {}
            if log is not None:
                log.close()
        finally:
            if debug_token is not None:
                reset_llm_debug_sink(debug_token)
            if directory is not None:
                for key, previous in recording_env.items():
                    if previous is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = previous
        summary["ok"] = not summary["errors"] and summary["stop_reason"] not in (None, "error", "cancelled", "interrupted")
        awaiting_input = bool(summary.get("pending_input")) or summary["stop_reason"] == "waiting_for_user"
        summary["completed"] = summary["ok"] and summary["stop_reason"] == "end_turn" and not awaiting_input
        summary["runStatus"] = ("error" if not summary["ok"] else
                                "awaiting_input" if awaiting_input else
                                "completed" if summary["completed"] else "incomplete")
        summary["stats"]["elapsed_seconds"] = time.monotonic() - started
        if directory is not None:
            (directory / "cli-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print("\n" + json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt")
    parser.add_argument("--config")
    parser.add_argument("--workspace")
    parser.add_argument("--base-url")
    parser.add_argument("--headers-env", help="Environment variable containing MemSense request headers")
    parser.add_argument("--state-dir")
    parser.add_argument("--memory-dir", help="Directory for ordinary memory, independent of experience state")
    parser.add_argument("--auto-select-first", action="store_true",
                        help="Reply with the first structured choice; missing facts still wait for user input")
    parser.add_argument("--tenant")
    parser.add_argument("--user")
    parser.add_argument("--session-id")
    parser.add_argument("--resume", action="store_true", help="Append a user turn to the existing --session-id")
    parser.add_argument("--record-dir", help="Write complete native sessions, traces, events and provider diagnostics")
    parser.add_argument("--no-learn", action="store_true", help="Recall experience without learning from this run")
    parser.add_argument("--json", action="store_true", help="Print the execution summary after the response")
    parser.add_argument("--mode", choices=("observe", "shadow", "assist"), default="observe")
    args = parser.parse_args()
    if args.resume and not args.session_id:
        parser.error("--resume requires --session-id")
    try:
        summary = asyncio.run(pilot(args))
    except KeyboardInterrupt:
        return 130
    return 0 if summary["completed"] else 2 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

"""Line-oriented host for orchestrator sessions. Only one reader owns stdin."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import sys
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.key_binding import KeyBindings

from .agent_profiles import display_text
from .orchestration_session import OrchestrationSession, Reply


def format_state(kind: str, data: dict[str, Any]) -> str:
    if kind == "approval":
        info = {key: data.get(key) for key in ("scope", "requested_scope", "path", "grant_directory",
                                                     "command", "risk", "reason")
                if data.get(key)}
        key = data["approval_id"]
        return (f'[{data["dispatch_id"]}] Permission required for this dispatch: {json.dumps(info, ensure_ascii=False)}'
                f'  /approve {key}  /deny {key}')
    return (f'[{data["dispatch_id"]} · {data["worker_id"]}] {data["title"]} — '
            f'{data["status"]} {data.get("activity", "")}').strip()


async def command(session: OrchestrationSession, line: str) -> str:
    """Handle controls even while the main model is busy."""
    words = line.split()
    if not words:
        return ""
    if words == ["/status"]:
        summaries = []
        for row in session.store.records.values():
            detail = row.detail()
            owner = row.parent_id or "root"
            summaries.append(display_text(
                f'{owner} → {format_state("status", detail)} · {row.alias} · '
                f'elapsed {detail["elapsed_s"]}s · idle {detail["idle_s"]}s'
            ))
        summaries.extend(display_text(format_state("approval", a)) for a in session.approvals.values())
        return "\n".join(summaries) or "No dispatches."
    if words == ["/cancel"]:
        if session.root:
            session.root.control.request_cancel()
        return "Current reply interrupted. Use /status for background work."
    if words == ["/stop", "all"]:
        for key in list(session.branches):
            session.stop(key)
        return "Stopping all branches."
    if len(words) == 2:
        action, key = words
        if action == "/stop":
            return f"Stopping {key}" if session.stop(key) else "No such active dispatch."
        if action in ("/approve", "/deny"):
            try:
                ok = await session.respond(key, action == "/approve")
            except ValueError:
                return "This approval option is not supported. No grant was issued."
            return "Decision sent." if ok else "No such pending approval."
    if line.startswith("/"):
        return "/status   /stop D1   /stop all   /approve ID   /deny ID   /cancel   /quit"
    session.submit(line)
    return ""


async def run_cli(session: OrchestrationSession, *, task: str | None, json_summary: bool,
                  initial_goal: str | None = None) -> int:
    """Keep one editor open while short root runs and permission requests arrive."""
    def show(kind, data):
        if not (task and json_summary):
            print(display_text(format_state(kind, data)), flush=True)

    def show_reply(response: Reply) -> None:
        # Live state already reported registration. Never rebuild filtered tool text.
        if response.ack_body is not None and not response.text.strip():
            return
        if task:
            print(response.text)
        else:
            label = ",".join(response.dispatches or response.accepted) or response.request_id[:8]
            print(f"[{label}] {response.text}", flush=True)

    session.on_state = show
    if task:
        # Leave earlier undelivered results for the next interactive session.
        await session.start(replay_notifications=False)
    async with session:
        if task:
            first = await session.submit(task)
            await session.wait_idle()
            results = []
            while not session.replies.empty():
                response = session.replies.get_nowait()
                if response.request_id == first.request_id:
                    results.append(response)
            success = all(r.success for r in results) and all(
                session.store.records[dispatch_id].status == "completed"
                for r in results for dispatch_id in r.dispatches
            )
            if json_summary:
                final = [r.text for r in results if r.text.strip()] or [first.text]
                print(json.dumps(dict(success=success, final_content="\n".join(final),
                                      artifacts=[a for r in results for a in r.artifacts],
                                      accepted=[did for r in results for did in r.accepted]),
                                 ensure_ascii=False))
            else:
                for result in results:
                    show_reply(result)
            return 0 if success else 1

        async def render():
            while True:
                show_reply(await session.replies.get())

        kb = KeyBindings()

        @kb.add("escape")
        def cancel(_):
            if session.root:
                session.root.control.request_cancel()
                print("Interrupting reply only. Background tasks remain active.")

        terminal = sys.stdin.isatty()
        editor = PromptSession(key_bindings=kb) if terminal else None
        print("Orchestrator ready. /status  /stop D1  /approve ID  /deny ID  /quit", flush=True)
        if initial_goal and initial_goal.strip():
            session.submit(initial_goal)
        printer = asyncio.create_task(render())
        try:
            from contextlib import nullcontext
            with patch_stdout() if terminal else nullcontext():
                while True:
                    try:
                        if editor:
                            line = await editor.prompt_async("You › ")
                        else:
                            line = await asyncio.to_thread(sys.stdin.readline)
                            if not line:
                                session.interactive = False
                                for token in list(session.approvals):
                                    await session.respond(token, False)
                                await session.wait_idle()
                                await asyncio.sleep(0)
                                break
                    except (EOFError, KeyboardInterrupt):
                        break
                    line = line.strip()
                    if line in ("/exit", "/quit", "/q"):
                        if session.branches:
                            print("Closing active branches:", ", ".join(session.branches))
                        break
                    result = await command(session, line)
                    if result:
                        print(result, flush=True)
        finally:
            printer.cancel()
            with suppress(asyncio.CancelledError):
                await printer
    return 0


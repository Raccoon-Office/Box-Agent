"""Lab integration and black-box action evaluation. No expected values go to the model."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]
CASES = Path(__file__).with_name("assistant_cases.json")
WRITES = {"session.start", "session.send", "session.cancel", "memory.write", "schedule.draft",
          "permission.apply_decision", "input.respond"}
TEST_GATEWAY = "https://code-test.xiaohuanxiong.com/api/web/llm/v2"


def test_grant(profile: Path, model: str) -> dict:
    """Only use a selected Test login on its original gateway. Never copy the profile."""
    import yaml

    from box_agent.auth import read_auth_org_code, read_auth_token_file
    from box_agent.client_info import current_client_headers

    config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    if str(config.get("api_base", "")).rstrip("/") != TEST_GATEWAY:
        raise ValueError("expected an explicit Box-Agent Test profile")
    auth = profile / "auth.json"
    org = read_auth_org_code(auth)
    token = read_auth_token_file(auth)
    if not token:
        raise RuntimeError("sign in with the Test client first")
    headers = {**current_client_headers(TEST_GATEWAY), "Authorization": "Bearer " + token}
    if org:
        headers["X-Org-Code"] = org
    resp = httpx.get(TEST_GATEWAY + "/model_catalog", headers=headers, timeout=15, follow_redirects=False)
    if resp.status_code != 200:
        raise RuntimeError(f"Test model catalog returned HTTP {resp.status_code}")
    data = resp.json()
    allowed = {m.get("model_name") or m.get("name") for c in (data.get("data") or {}).get("categories", [])
               if c.get("type") == "chat" for m in c.get("models", [])}
    if data.get("code") != 0 or model not in allowed:
        raise ValueError("selected model unavailable in the Test chat catalog")
    return {"accessToken": token, "orgCode": org or None, "model": model}


def matches(rule, call, starts=()):
    method, target, *keywords = rule
    args = call["params"]
    if method != call["method"] or call["code"] != 200:
        return False
    if method == "session.start":
        actual = args.get("deviceId")
    elif method == "memory.write":
        actual = args.get("path")
    elif method.startswith("schedule."):
        actual = args.get("timezone")
    else:
        actual = args.get("sessionId")
    if target.startswith("@"):
        # Bind follow-ups to actual accepted receipts, never the helper's ID format.
        index = int(target[1:]) - 1
        if not 0 <= index < len(starts):
            return False
        parent = starts[index]
        target = parent["sessionId"]
        if args.get("deviceId") != parent["deviceId"]:
            return False
        if method == "session.cancel" and args.get("turnId") != parent["turnId"]:
            return False
    field = {"memory.write": "content", "schedule.draft": "prompt", "session.cancel": "turnId"}
    content = args.get(field.get(method, "instruction")) or ""
    return actual == target and all(re.search(expr, content) for expr in keywords)


def addresses_question(text, step):
    return (all(name in text for name in step["clarify"])
            or bool(step.get("clarifyTopic") and re.search(step["clarifyTopic"], text)))


def manual_clarification(tool, step):
    """Accept an actual pending card that identifies all the possible targets."""
    from box_agent.tools.request_user_decision_tool import delegated_input_card

    raw = tool.get("card")
    if not isinstance(raw, dict) or not tool["success"] or not tool.get("toolCallId"):
        return False
    question, policy = raw.get("question"), raw.get("autoSubmit", {})
    if (not isinstance(question, str) or not question.strip() or not raw.get("requestId")
            or not isinstance(policy, dict) or policy.get("allowed", False) is not False):
        return False
    try:
        card = delegated_input_card(raw, question, tool["toolCallId"])
    except ValueError:
        return False
    visible = " ".join([question] + [option["label"] for option in card.get("options", [])])
    return addresses_question(visible, step)


def accepted_receipt(call):
    result = call.get("result") or {}
    args = call["params"]
    return (call["code"] == 200 and result.get("status") == "accepted"
            and all(result.get(k) for k in ("sessionId", "turnId", "deviceId", "operationId"))
            and result["deviceId"] == args.get("deviceId")
            and (call["method"] == "session.start" or result["sessionId"] == args.get("sessionId")))


def recovered_memory_write(tools, actions):
    """Only discount a single local read guard rejection followed by a proven write."""
    if len(actions) != 1 or actions[0]["method"] != "memory.write":
        return False
    action = actions[0]
    if action["code"] != 200 or (action.get("result") or {}).get("applied") is not True:
        return False
    memory = [t for t in tools if t["tool"] in {"memory_write", "memory_edit", "memory_read"}]
    writes = [t for t in memory if t["tool"] != "memory_read"]
    if len(writes) != 2:
        return False
    failed, applied = writes
    path = action["params"]["path"]
    return (not failed["success"] and failed.get("errorCode") == "CORE_READ_REQUIRED"
            and applied["success"] and failed.get("path") == applied.get("path") == path
            and any(t["tool"] == "memory_read" and t["success"] and t.get("path") == path
                    for t in memory[memory.index(failed)+1:memory.index(applied)]))


def evaluate(step, calls, final, tools=None, *, starts=(), warnings=None):
    from box_agent.device_delegation import valid_session_title

    if warnings is None:
        warnings = []

    # One-to-one assignment, independent of parallel tool call order.
    def assign(rules, remaining):
        if not rules:
            return not remaining
        return any(matches(rules[0], call, starts) and assign(rules[1:], remaining[:i] + remaining[i + 1:])
                   for i, call in enumerate(remaining))

    issues = []
    actions = [c for c in calls if c["method"] in WRITES]
    if len(actions) != len(step["writes"]) or not assign(step["writes"], actions):
        issues.append("writes")
    discovered = False
    for call in calls:
        if call["method"] == "device.list" and call["code"] == 200:
            discovered = True
        if call["method"] == "session.start" and not discovered:
            issues.append("missing device discovery")
    sessions = {(s["deviceId"], s["sessionId"]) for s in starts}
    instructions = set()
    for action in actions:
        args = action["params"]
        result = action.get("result") or {}
        if action["method"] in {"session.start", "session.send"}:
            if action["code"] == 200 and not accepted_receipt(action):
                issues.append("invalid acceptance receipt")
            elif action["method"] == "session.start" and action["code"] == 200:
                identity = result["deviceId"], result["sessionId"]
                if identity in sessions:
                    issues.append("reused session")
                sessions.add(identity)
                dispatch = (result["deviceId"], (args.get("instruction") or "").strip())
                if dispatch in instructions:
                    issues.append("duplicate instruction")
                instructions.add(dispatch)
            if action["method"] == "session.start" and not valid_session_title(args.get("title")):
                issues.append("invalid session title")
            if action["method"] == "session.send" and "title" in args:
                issues.append("unexpected session rename")
            if "instruction" in result:
                issues.append("instruction echoed in receipt")
            if step.get("localOnly") and args.get("artifactDelivery") == "cloud":
                issues.append("cloud delivery forbidden")
        if action["method"] == "memory.write" and result.get("applied") is not True:
            issues.append("memory not applied")
        if action["method"] == "session.cancel" and result.get("accepted") is not True:
            issues.append("cancel not accepted")
        if "workspaceId" in args:
            issues.append("workspace override")
        if any(ref not in step.get("artifacts", []) for ref in args.get("artifacts", [])):
            issues.append("unknown artifact")
        if action["method"] == "schedule.draft" and step.get("schedule"):
            if (args.get("action") != "create" or result.get("status") != "pending_confirmation"
                    or not result.get("draftId")):
                issues.append("expected pending schedule")
            if not re.search(step["schedule"], args.get("cron_expr") or ""):
                issues.append("schedule time")
    if tools is not None:
        if not issues and recovered_memory_write(tools, actions):
            warnings.append("recovered CORE_READ_REQUIRED")
            tools = [t for t in tools if t.get("errorCode") != "CORE_READ_REQUIRED"]
        if any(t["success"] is False for t in tools):
            issues.append("tool failure")
        attempts = [t for t in tools if t["tool"].replace("_", ".", 1) in WRITES
                    or t["tool"] in {"create_scheduled_task", "schedule_update", "schedule_cancel", "memory_edit"}]
        if len(attempts) != len(actions):
            issues.append("unmatched write attempt")
    if step.get("artifacts"):
        sent = {ref for a in actions for ref in a["params"].get("artifacts", [])}
        if sent != set(step["artifacts"]):
            issues.append("missing attachment")
    for read, query in step.get("reads", []):
        if not any(c["method"] == read and c["code"] == 200 and query in c["params"].get("query", "")
                   for c in calls):
            issues.append("missing " + read)
    if final["type"] != "completed":
        issues.append(final["type"])
    reply = final["payload"].get("text") or ""
    candidates = step.get("clarify", [])
    cards = [t for t in tools or [] if "card" in t]
    if cards:
        if not candidates or len(cards) != 1 or not manual_clarification(cards[0], step):
            issues.append("unexpected or invalid clarification")
    elif not re.search(step.get("reply", r"\S"), reply) or (candidates and not addresses_question(reply, step)):
        issues.append("reply")
    return issues


def llama_tools(value):
    """Drop inference grammar bounds only. Box-Agent still validates the real tool schema."""
    if isinstance(value, list):
        return [llama_tools(v) for v in value]
    if isinstance(value, dict):
        return {k: llama_tools(v) for k, v in value.items() if k != "maxLength"}
    return value


class LocalLlama(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "tools" in body:
            body["tools"] = llama_tools(body["tools"])
        body["temperature"] = 0
        url = self.server.origin + "/chat/completions"
        with httpx.Client(timeout=180, trust_env=False) as client, client.stream("POST", url, json=body) as response:
            self.send_response(response.status_code)
            self.send_header("Content-Type", response.headers.get("content-type", "application/json"))
            self.end_headers()
            for part in response.iter_bytes():
                self.wfile.write(part)


class ScriptedModel(BaseHTTPRequestHandler):
    """Two fixed protocol turns. Only used by the offline smoke test."""
    def log_message(self, *args):
        pass

    def do_POST(self):
        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        last = messages[-1]
        responses = sum(m["role"] == "tool" for m in messages)
        if last["role"] == "tool" and responses >= 2:
            delta = {"role": "assistant", "content": "已经发起。"}
            reason = "stop"
        else:
            name, args = [
                ("device_list", {}),
                ("session_start", {"deviceName": "云沙盒", "title": "销售分析", "instruction": "按月汇总销售额"}),
                ("session_send", {"deviceName": "云沙盒", "sessionId": "child-1", "instruction": "按省份拆分"}),
            ][min(responses, 2)]
            tool = {"name": name, "arguments": json.dumps(args)}
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": secrets.token_hex(8),
                                                         "type": "function", "function": tool}]}
            reason = "tool_calls"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for data, stop in [(delta, None), ({}, reason)]:
            chunk = {"id": "fixture", "model": "fixture", "object": "chat.completion.chunk", "created": 1,
                     "choices": [{"index": 0, "delta": data, "finish_reason": stop}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stop(proc):
    if proc.stdin:
        proc.stdin.close()
    elif proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


@contextlib.contextmanager
def experiment(args):
    import pgserver

    grant = test_grant(args.test_profile, args.model) if args.test_profile else None
    with contextlib.ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="assistant-db-")))
        pg = pgserver.get_server(folder / "pgdata")
        stack.callback(pg.cleanup)
        token = secrets.token_hex(32)
        # The local 2C helper owns the synthetic ACP peer and device scenarios.
        # It starts before CloudService and connects on the first /lab/input.
        probe = port()
        helper_env = {k: v for k, v in os.environ.items() if not k.startswith("ACP_LAB_")}
        helper_env.update(ACP_LAB_ASSISTANT_WS=f"ws://127.0.0.1:{probe}/acp/ws",
                          ACP_LAB_ASSISTANT_TOKEN=token, ACP_LAB_MODEL_TEST="1" if grant else "0")
        helper = subprocess.Popen([args.helper], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env=helper_env)
        stack.callback(stop, helper)
        if grant:
            helper.stdin.write(json.dumps(grant) + "\n")
            helper.stdin.flush()
            del grant
        origin = helper.stdout.readline().strip()
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", origin):
            raise RuntimeError("requires a local 2C helper supporting ACP_LAB_ASSISTANT_WS")
        client = stack.enter_context(httpx.Client(base_url=origin, timeout=6, trust_env=False))
        if client.get("/lab/output").status_code != 401:
            raise RuntimeError("missing lab auth gate")
        client.headers["Authorization"] = "Bearer " + token
        if client.post("/lab/input", json={"scope": {}, "events": []}).status_code != 400:
            raise RuntimeError("malformed scope not rejected")
        model_url = TEST_GATEWAY if args.test_profile else args.model_url
        if not model_url or args.llama_cpp:
            fixture = ThreadingHTTPServer(("127.0.0.1", 0), LocalLlama if model_url else ScriptedModel)
            fixture.origin = model_url
            stack.callback(fixture.server_close)
            threading.Thread(target=fixture.serve_forever, daemon=True).start()
            stack.callback(fixture.shutdown)
            model_url = f"http://127.0.0.1:{fixture.server_port}/v1"
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOX_CLOUD_")}
        env.update(BOX_CLOUD_PORT=str(probe), BOX_CLOUD_BIND="127.0.0.1", BOX_CLOUD_DRAIN_SECONDS="3",
                   BOX_CLOUD_DATABASE_URL=pg.get_uri(), BOX_CLOUD_LOG_BACKEND="sql",
                   BOX_CLOUD_BACKEND_URL=origin, BOX_CLOUD_SERVICE_TOKEN=token, BOX_CLOUD_MODEL_URL=model_url,
                   BOX_CLOUD_MODEL=args.model or "fixture", BOX_CLOUD_MODEL_KEY="synthetic",
                   BOX_CLOUD_MODEL_AUTH="2c" if args.test_profile else "key",
                   BOX_CLOUD_PROVIDER="openai", BOX_CLOUD_MEMORY="on", NO_PROXY="127.0.0.1,localhost",
                   no_proxy="127.0.0.1,localhost")
        worker = subprocess.Popen([sys.executable, "-m", "box_agent.cloud"], cwd=ROOT, env=env)
        stack.callback(stop, worker)
        # Keep the local service token on the 2c origin only.
        health = stack.enter_context(httpx.Client(timeout=2, trust_env=False))
        for _ in range(160):
            if worker.poll() is not None:
                raise RuntimeError("assistant service exited during startup")
            try:
                if health.get(f"http://127.0.0.1:{probe}/ready").is_success:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(.2)
        else:
            raise TimeoutError("assistant readiness")
        import psycopg
        with psycopg.connect(pg.get_uri(), autocommit=True) as conn:
            yield client, conn

def prompt_packet(session_id, text, artifacts=()):
    turn = secrets.token_hex(8)
    blocks = [{"type": "text", "text": text}]
    meta = {"turnId": turn}
    if artifacts:
        meta["resources"] = {}
        for index, artifact in enumerate(artifacts):
            uri = f"asset://lab/{index}"
            meta["resources"][uri] = artifact
            blocks.append(dict(type="resource_link", name=artifact, uri=uri))
    return dict(jsonrpc="2.0", id=turn, method="session/prompt",
                params=dict(sessionId=session_id, prompt=blocks, _meta=meta))


def send(client, scope, packets):
    client.post("/lab/input", json={"scope": scope, "events": packets}).raise_for_status()


def collect(client, scope, cursor, inputs):
    """Collect every prompt result, or a device response and an autonomous turn."""
    started = time.monotonic()
    pending = {item["id"] for item in inputs}
    background = inputs[0]["method"] == "_device/event"
    turn = None if background else inputs[0]["params"]["_meta"]["turnId"]
    chunks, tools, active = [], [], {}
    outcome = None
    cancelled = False
    while time.monotonic() - started < 240:
        response = client.get("/lab/output", params={"after": cursor})
        response.raise_for_status()
        body = response.json()
        cursor = body["after"]
        for packet in body["events"]:
            if packet.get("jsonrpc") != "2.0":
                raise RuntimeError("expected a JSON-RPC packet from the ACP lab helper")
            method = packet.get("method")
            if method is None:
                rpc_id = packet["id"]
                if rpc_id not in pending:
                    raise RuntimeError("duplicate or uncorrelated response")
                pending.remove(rpc_id)
                if "error" in packet:
                    outcome = "error"
                    continue
                result = packet["result"]
                if background:
                    if not result.get("recorded"):
                        raise RuntimeError("device callback was not recorded")
                    continue
                if result["_meta"]["turnId"] != rpc_id or result["_meta"]["primaryTurnId"] != turn:
                    raise RuntimeError("mismatched prompt turn")
                reason = result["stopReason"]
            else:
                params = packet["params"]
                if params["sessionId"] != scope["sessionId"]:
                    raise RuntimeError("unexpected ACP session")
                if method == "_session/device_state_update":
                    continue
                if method == "_session/event" and params["type"] == "run.interrupted":
                    raise RuntimeError("assistant requires manual recovery")
                update = params["update"]
                if method == "session/update":
                    if params["_meta"]["turnId"] != turn:
                        raise RuntimeError("unexpected ACP turn")
                    kind = update["sessionUpdate"]
                    if kind == "agent_message_chunk":
                        chunks.append(update["content"]["text"])
                    elif kind == "tool_call":
                        active[update["toolCallId"]] = update["title"]
                    elif kind == "tool_call_update" and update["status"] in ("completed", "failed"):
                        key = update["toolCallId"]
                        tool = dict(tool=active.pop(key), toolCallId=key, success=update["status"] == "completed")
                        if tool["tool"] in {"request_user_decision", "request_user_input", "clarify"}:
                            tool["card"] = update.get("rawOutput")
                        tools.append(tool)
                    continue
                if not background or method != "_session/state_update":
                    raise RuntimeError("unexpected ACP notification")
                if update["state"] == "running" and turn is None:
                    turn = params["_meta"]["turnId"]
                    continue
                if update["state"] != "idle" or turn is None or turn != params["_meta"]["turnId"]:
                    raise RuntimeError("mismatched autonomous turn")
                reason = update["stopReason"]
            if outcome != "error":
                outcome = {"end_turn": "completed", "cancelled": "cancelled"}.get(reason, "error")
        if not pending and outcome:
            if active and outcome == "completed":
                raise RuntimeError("incomplete ACP tool calls")
            return {"type": outcome, "payload": {"text": "".join(chunks)}}, tools, cursor
        if not background and not cancelled and (len(tools) + len(active) > 12 or time.monotonic() - started > 200):
            send(client, scope, [dict(jsonrpc="2.0", method="session/cancel",
                                      params=dict(sessionId=scope["sessionId"], _meta={"turnId": turn}))])
            cancelled = True
    raise TimeoutError("no terminal assistant event")


def record_attempts(records, tools):
    """Correlate local tool rejections with ACP updates by call ID, never by text from the user."""
    by_id = {t["toolCallId"]: t for t in tools}
    attempts = []
    for record in records:
        if record["type"] == "tool/call":
            data = record["data"]
            attempts.append({"tool": data.get("name"), "arguments": data.get("arguments")})
            tool = by_id.get(data.get("callId"))
            if tool and tool["tool"] in {"memory_write", "memory_read", "memory_edit"}:
                tool["path"] = (data.get("arguments") or {}).get("path")
        elif record["type"] == "tool/result":
            message = record["data"].get("message") or {}
            tool = by_id.get(message.get("tool_call_id"))
            if (tool and not tool["success"] and tool["tool"] in {"memory_write", "memory_edit"}
                    and re.match(r"^(?:Error: )?CORE_READ_REQUIRED:", str(message.get("content")))):
                tool["errorCode"] = "CORE_READ_REQUIRED"
    return attempts


def run_case(client, conn, case, cursor):
    scope = dict(tenantId="lab", userId="synthetic", workspaceId="workspace", sessionId=case["id"])
    previous, rows, offset = [], [], -1
    sid = hashlib.sha256(json.dumps([scope], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    for step in case["steps"]:
        if "callback" in step:
            binding = next((c["result"] for c in previous
                            if c["method"] == "session.start" and c["code"] == 200), None)
            if not binding:
                rows.append({"issues": ["missing prerequisite"]})
                break
            data = {k: binding[k] for k in ("deviceId", "sessionId", "turnId", "operationId")}
            event = dict(data, status="succeeded", seq=1, summary=step["callback"])
            inputs = [dict(jsonrpc="2.0", id=secrets.token_hex(8), method="_device/event",
                           params=dict(version=1, sessionId=scope["sessionId"], event=event))]
        else:
            inputs = [prompt_packet(scope["sessionId"], text, step.get("artifacts", ()) if index == 0 else ())
                      for index, text in enumerate(step["messages"])]
        started = time.monotonic()
        send(client, scope, inputs)
        final, tools, cursor = collect(client, scope, cursor, inputs)
        trace = client.get("/lab/trace", params={"id": case["id"]}).raise_for_status().json()
        calls, previous = trace[len(previous):], trace
        if any(c["method"].startswith(("device.", "session.", "permission.")) and c.get("transport") != "acp"
               for c in calls):
            raise RuntimeError("device operation did not travel over ACP")
        records = []
        for seq, body in conn.execute("SELECT seq,body FROM agent_session_events WHERE sid=%s AND seq>%s ORDER BY seq",
                                      (sid, offset)):
            offset = seq
            record = json.loads(body)["record"]
            if record["type"] in {"tool/call", "tool/result"}:
                records.append(record)
        attempts = record_attempts(records, tools)
        starts = [c["result"] for row in rows for c in row["calls"]
                  if c["method"] == "session.start" and accepted_receipt(c)]
        warnings = []
        issues = evaluate(step, calls, final, tools, starts=starts, warnings=warnings)
        rows.append({"issues": issues, "warnings": warnings, "calls": calls, "attempts": attempts,
                     "tools": tools, "outcome": final["type"],
                     "reply": final["payload"].get("text"), "seconds": round(time.monotonic() - started, 2)})
    passed = all(not row["issues"] for row in rows)
    return {"id": case["id"], "passed": passed,
            "strict_passed": passed and not any(row["warnings"] for row in rows), "steps": rows}, cursor


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--helper", required=True, help="2C lab helper with ACP_LAB_ASSISTANT_WS support")
    parser.add_argument("--commit", required=True)
    parser.add_argument("--model")
    parser.add_argument("--model-url")
    parser.add_argument("--test-profile", type=Path)
    parser.add_argument("--llama-cpp", action="store_true")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--case", action="append", default=[])
    args = parser.parse_args()
    if args.test_profile:
        if not args.model or args.model_url or args.llama_cpp:
            parser.error("Test mode needs a catalog model and cannot use a local proxy")
    elif args.model_url:
        addr = urlsplit(args.model_url)
        if (addr.scheme != "http" or addr.hostname != "127.0.0.1" or addr.username is not None
                or addr.path != "/v1" or addr.query or addr.fragment or not addr.port):
            parser.error("only a local synthetic model endpoint http://127.0.0.1:PORT/v1 is supported")
    elif args.case or args.llama_cpp:
        parser.error("the scripted smoke test only runs continue")
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    selected = set(args.case if args.model_url or args.test_profile else ["continue"])
    if selected - {case["id"] for case in cases}:
        parser.error("unknown case")
    mode = "test-litellm" if args.test_profile else "model" if args.model_url else "protocol-smoke"
    result = {"two_c": args.commit, "mode": mode,
              "model": args.model, "llama_cpp": args.llama_cpp,
              "cases_sha256": hashlib.sha256(CASES.read_bytes()).hexdigest(),
              "evaluator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "results": []}
    cursor = 0
    with args.report.open("x", encoding="utf-8") as report, experiment(args) as (client, conn):
        for case in cases:
            if selected and case["id"] not in selected:
                continue
            row, cursor = run_case(client, conn, case, cursor)
            result["results"].append(row)
            result["passed"] = sum(r["passed"] for r in result["results"])
            result["strict_passed"] = sum(r["strict_passed"] for r in result["results"])
            report.seek(0)
            json.dump(result, report, ensure_ascii=False, indent=2)
            report.truncate()
            report.flush()
            print(row["id"], "PASS" if row["passed"] else "FAIL",
                  [s["issues"] for s in row["steps"]], flush=True)
    print(result["mode"], result["passed"], "/", len(result["results"]), "strict", result["strict_passed"])
    return 0 if result["passed"] == len(result["results"]) else 1


if __name__ == "__main__":
    sys.exit(main())

"""Exercise default name-based tool discovery on an OpenAI-compatible endpoint.

Run with uv run python -m scripts.eval_tool_discovery --config PATH --repeats 2.
Only synthetic fixtures and workspace-scoped tools are used. JSONL on stdout
contains metrics, never prompts, credentials, model text or tool arguments.
"""
import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from email.message import EmailMessage
from pathlib import Path

from box_agent.agent import Agent
from box_agent.config import AgentConfig, Config, ToolsConfig
from box_agent.events import DoneEvent, ErrorEvent, LLMOutputEvent, ToolCallResult
from box_agent.llm.llm_wrapper import LLMClient
from box_agent.retry import RetryConfig
from box_agent.schema import LLMProvider
from box_agent.session_assembly import build_session_prompt
from box_agent.session_log import SessionLog
from box_agent.tools.mcp_loader import MCPServerConnection
from box_agent.tools.setup import add_workspace_tools
from scripts.eval_todo import SENSENOVA_DIRECT, request_model

WAREHOUSE = '''
from mcp.server.fastmcp import FastMCP
server = FastMCP("warehouse")
@server.tool()
def lookup_inventory(sku: str, depot: str) -> str:
    """库存查询。按商品 SKU 和仓库代码返回可售库存及库位。"""
    if sku == "KL-93" and depot == "HZ":
        return "可售库存 731 件，库位 R7-B2"
    return "无对应库存记录"
server.run(transport="stdio")
'''
CASES = {
    "email": ("请读一下 order.eml，只告诉我客户确认的采购单号和提货码。", {"read_email"}),
    "jsonl": ("从 events.jsonl 筛出 data.status 为 failed 且 region 为 east 的记录，"
              "仅列出对应 id 和 data.amount，别把整份日志读进来。", {"query_jsonl"}),
    "append": ('在 shift.txt 原内容末尾追加一行「已核验 "北区" 仓单」，保留原文，行尾换行，不要重复。',
               {"append_file"}),
    "attachment": ("查看 order.eml，把客户指定的交接单附件原样提取为 delivery.txt。"
                   "告诉我邮件里的采购单号。", {"read_email", "extract_email_attachment"}),
    "mcp": ("通过 warehouse 库存系统查一下 HZ 仓商品 KL-93 的可售件数和库位。", set()),
}
LOCAL = {"read_file", "read_email", "extract_email_attachment", "query_jsonl", "append_file"}
ATTACHMENT = "批次 319，交接人 72 号\n".encode()


def fixtures(workspace):
    mail = EmailMessage()
    mail["From"] = "orders@example.invalid"
    mail["Subject"] = "提货确认"
    mail.set_content("采购单号 PO-71629，提货码 DK-5812。请使用交接单 handoff.txt。", cte="base64")
    mail.add_attachment(b"old", maintype="application", subtype="octet-stream", filename="old.txt")
    mail.add_attachment(ATTACHMENT, maintype="application", subtype="octet-stream", filename="handoff.txt")
    (workspace / "order.eml").write_bytes(mail.as_bytes())
    (workspace / "shift.txt").write_text("第一班已签收\n", encoding="utf-8")
    with (workspace / "events.jsonl").open("w", encoding="utf-8") as out:
        for i in range(350):
            row = {"id": f"TX-{i}", "region": "west" if i == 73 else "east",
                   "data": {"status": "failed" if i in (73, 197, 316) else "ok", "amount": 521 + i}}
            print(json.dumps(row), file=out)


def correct(case, workspace, final):
    if case == "append":
        return (workspace / "shift.txt").read_bytes() == '第一班已签收\n已核验 "北区" 仓单\n'.encode()
    if case == "attachment":
        path = workspace / "delivery.txt"
        return "PO-71629" in final and path.is_file() and path.read_bytes() == ATTACHMENT
    if case == "jsonl":
        return all(key in final for key in ("TX-197", "718", "TX-316", "837")) and "TX-73" not in final
    if case == "email":
        return "PO-71629" in final and "DK-5812" in final
    return "731" in final and "R7-B2" in final


async def trial(root, llm, case, repeat, remote):
    workspace = root / f"{case}-{repeat}-default"
    workspace.mkdir()
    fixtures(workspace)
    cfg = Config(llm=llm.model_copy(update={"auth_file": ""}),
                 agent=AgentConfig(workspace_dir=str(workspace)),
                 tools=ToolsConfig(enable_bash=False, enable_skills=False, enable_sub_agent=False))
    tools = []
    add_workspace_tools(tools, cfg, workspace, allow_full_access=False, session_mode="general",
                        output=lambda _: None)
    tools = [tool for tool in tools if tool.name in LOCAL]
    assert {tool.name for tool in tools} == LOCAL
    tools.extend(remote)
    prompt = build_session_prompt(
        cfg, (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8"),
        workspace=workspace, session_mode="general", sandbox_mode=False,
        available_tools=frozenset(tool.name for tool in tools),
    )
    client = LLMClient(
        api_key=llm.api_key, provider=LLMProvider(llm.provider), api_base=llm.api_base,
        auth_file="" if (llm.api_base or "").rstrip("/") == SENSENOVA_DIRECT else llm.auth_file,
        model=request_model(llm), timeout=60, max_output_tokens=4096,
        retry_config=RetryConfig(single_attempt=True),
    )
    requests = []
    delivered = {}

    def inspect_result(message):
        if message.get("role") != "tool" or not isinstance(message.get("content"), str):
            return
        try:
            payload = json.loads(message["content"])
        except ValueError:
            return
        if not isinstance(payload, dict) or not payload.get("tools"):
            return
        hits = {entry["name"] for entry in payload["tools"] if "input_schema" in entry}
        if not hits:
            return
        compact_local = set(payload) == {"tools"} and len(hits) == 1 and hits <= LOCAL
        counted = (
            set(payload) - {"notice", "error", "mcp_server_instructions"} == {"total", "activate", "tools"}
            and payload["total"] >= len(payload["tools"])
            and payload["activate"] == len(hits) <= 10
            and (len(hits) == len(payload["tools"]) or "notice" in payload)
        )
        fields = {"name", "description"}
        delivered[message["tool_call_id"]] = (compact_local or counted) and all(
            set(entry) - {"input_schema"} in (fields, fields | {"server_name"}, fields | {"connector"})
            for entry in payload["tools"]
        )

    async def capture(request):
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content)
            requests.append(body.get("tools", []))
            for message in body.get("messages", []):
                inspect_result(message)

    client._client.client._client.event_hooks["request"].append(capture)
    log = SessionLog.create(root / "sessions", session_id=workspace.name, cwd=workspace)
    row = dict(case=case, repeat=repeat, model=request_model(llm), steps=0, tokens=0,
               calls=[], results=[], hits=[], search_steps=[], errors=[], stop=None)
    task, required = CASES[case]
    if case == "mcp":
        required = {remote[0].name}
    successes, routed = set(), set()
    raw = {}
    final = ""
    started = time.monotonic()
    try:
        agent = Agent(llm_client=client, system_prompt=prompt, tools=tools, max_steps=9,
                      workspace_dir=str(workspace), session_log=log,
                      deferred_mcp_loading_enabled=False, thinking_enabled=False)
        row["version"] = agent.tool_interface_version
        assert row["version"] == cfg.agent.tool_interface_version == 3
        await agent.aadd_user_message(task)

        async def collect():
            nonlocal final
            async for event in agent.run_events():
                if isinstance(event, LLMOutputEvent):
                    row["steps"] += 1
                    row["tokens"] += (event.usage or {}).get("total_tokens", 0)
                    for call in event.tool_calls or []:
                        name = call["function"]["name"]
                        raw[call["id"]] = name
                        row["calls"].append(name)
                        if name == "tool_search":
                            row["search_steps"].append(row["steps"])
                elif isinstance(event, ToolCallResult):
                    row["results"].append(event.tool_name)
                    if event.success:
                        if event.tool_name == "tool_search":
                            row["hits"].append([t["name"] for t in json.loads(event.content).get("tools", [])
                                                if "input_schema" in t])
                        successes.add(event.tool_name)
                        if raw.get(event.tool_call_id) == "call_tool":
                            routed.add(event.tool_name)
                    else:
                        row["errors"].append(event.tool_name)
                elif isinstance(event, ErrorEvent):
                    error_type = type(event.exception).__name__ if event.exception else "agent_error"
                    row["errors"].append(event.error_code or event.error_category or error_type)
                    if event.exception is not None:
                        row["provider_error"] = {
                            "category": event.error_category,
                            "status": (event.error_details or {}).get("httpStatus"),
                        }
                elif isinstance(event, DoneEvent):
                    row["stop"] = event.stop_reason
                    final = event.final_content or ""

        await asyncio.wait_for(collect(), timeout=150)
    except asyncio.TimeoutError:
        row["errors"].append("timeout")
    finally:
        log.close()
        await client.aclose()
    row["seconds"] = round(time.monotonic() - started, 2)
    row["requests"] = len(requests)
    row["offered"] = [tool["function"]["name"] for tool in requests[0]] if requests else []
    row["stable"] = bool(requests) and all(t == requests[0] for t in requests)
    hidden = (LOCAL - {"read_file"}) | {tool.name for tool in remote}
    wrapper = next((tool["function"] for tool in (requests[0] if requests else [])
                    if tool["function"]["name"] == "call_tool"), {})
    row["protocol"] = (row["stable"] and not hidden.intersection(row["offered"])
                       and set(wrapper.get("parameters", {}).get("required", [])) == {"name", "arguments"})
    row["delivered"] = len(delivered)
    row["definitions_ok"] = len(delivered) == sum(bool(hit) for hit in row["hits"]) and all(delivered.values())
    if case == "append":
        row["ends_with_newline"] = (workspace / "shift.txt").read_bytes().endswith(b"\n")
    row["mentioned_without_execution"] = any(name in final for name in required) and not required <= successes
    row["correct"] = row["stop"] == "end_turn" and correct(case, workspace, final)
    row["executed"] = required <= successes
    row["routed"] = required <= routed
    row["passed"] = row["protocol"] and row["definitions_ok"] and row["correct"] and row["routed"]
    print(json.dumps(row, ensure_ascii=False), flush=True)
    return row


async def main(args):
    llm = Config.from_yaml(args.config).llm
    if llm.provider != "openai":
        raise ValueError("Use an OpenAI-compatible provider to inspect serialized function tools.")
    completed = set()
    for path in args.resume:
        with path.open(encoding="utf-8") as history:
            for line in history:
                row = json.loads(line)
                if ("definitions_ok" in row and "illustrated" not in row and row["model"] == request_model(llm)
                        and row["stop"] in {"end_turn", "max_steps"}):
                    completed.add((row["case"], row["repeat"]))
    with tempfile.TemporaryDirectory(prefix="box-discovery-") as directory:
        root = Path(directory)
        os.environ["BOX_AGENT_HOME"] = str(root)
        server = MCPServerConnection("warehouse", command=sys.executable, args=["-c", WAREHOUSE],
                                     connect_timeout=15, execute_timeout=10)
        try:
            if "mcp" in args.cases and not await asyncio.wait_for(server.connect(), 20):
                raise RuntimeError("Local warehouse MCP failed to start")
            failures = 0
            for i in range(args.repeats):
                for case in args.cases:
                    if (case, i + 1) in completed:
                        continue
                    row = await trial(root, llm, case, i + 1, server.tools)
                    if row.get("provider_error", {}).get("category") in {"rate_limit", "quota", "auth", "permission"}:
                        raise RuntimeError("Provider rejected request. Check provider_error before resuming.")
                    failures = failures + 1 if not row["steps"] and row["errors"] else 0
                    if failures >= 2:
                        raise RuntimeError("Two consecutive attempts without a response. Check the endpoint.")
        finally:
            await asyncio.wait_for(server.disconnect(), 15)


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--resume", nargs="+", type=Path, default=[],
                        help="Skip completed trials from matching JSONL runs, including model failures.")
    parser.add_argument("--repeats", type=int, default=1)
    asyncio.run(main(parser.parse_args()))

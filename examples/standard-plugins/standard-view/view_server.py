"""Neutral standard-view MCP Apps fixture (stdio; Python standard library only)."""
import asyncio
import json
from pathlib import Path
import sys


URI = "ui://standard-view/view.html"
PAGE = {"uri": URI, "name": "Standard view", "mimeType": "text/html;profile=mcp-app"}
TEXT = {"type": "string", "maxLength": 2048}
SHOW = {
    "name": "show_text",
    "description": "Open a test card displaying the supplied text and this call's number.",
    "inputSchema": {"type": "object", "properties": {"text": TEXT}, "required": ["text"],
                    "additionalProperties": False},
    "_meta": {"ui": {"resourceUri": URI, "visibility": ["model"], "preferredDisplayMode": "panel"}},
}

MAX_SECONDS = 10
WAIT = {
    "name": "wait_for_text",
    "description": "Return this card's text after a short cancellable wait.",
    "inputSchema": {"type": "object", "properties": {
        "text": TEXT, "seconds": {"type": "integer", "minimum": 0, "maximum": MAX_SECONDS},
    }, "required": ["text", "seconds"], "additionalProperties": False},
    "_meta": {"ui": {"visibility": ["app"]}},
}


def send(request_id, **fields):
    print(json.dumps({"jsonrpc": "2.0", "id": request_id, **fields}), flush=True)


def tool_result(data):
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "structuredContent": data}


class Server:
    def __init__(self):
        self.count = 0
        self.waits = {}

    def finish_wait(self, rid, text):
        del self.waits[rid]
        send(rid, result={"content": [{"type": "text", "text": text}]})

    def call(self, rid, params):
        name = params.get("name")
        args = params.get("arguments")
        text = args.get("text") if isinstance(args, dict) else None
        if isinstance(text, str) and len(text) <= TEXT["maxLength"]:
            if name == "show_text" and set(args) == {"text"}:
                self.count += 1
                send(rid, result=tool_result({"text": text, "invocationCount": self.count}))
                return
            if name == "wait_for_text" and set(args) == {"text", "seconds"}:
                seconds = args["seconds"]
                if type(seconds) is int and 0 <= seconds <= MAX_SECONDS:
                    if len(self.waits) >= 8:
                        send(rid, error={"code": -32000, "message": "Too many pending waits"})
                    else:
                        self.waits[rid] = asyncio.get_running_loop().call_later(seconds, self.finish_wait, rid, text)
                    return
        send(rid, result={"isError": True, "content": [{"type": "text", "text": "Invalid tool name or arguments"}]})

    def handle(self, request):
        if not isinstance(request, dict):
            return
        rid = request.get("id")
        method = request.get("method")
        params = request.get("params", {})
        if "id" not in request:
            if method == "notifications/cancelled" and isinstance(params, dict):
                target = params.get("requestId")
                if type(target) in (int, str) and target in self.waits:
                    self.waits.pop(target).cancel()
                    send(target, error={"code": 0, "message": "Request cancelled"})
            return
        if type(rid) not in (int, str) or rid in self.waits:
            send(None, error={"code": -32600, "message": "Invalid or duplicate request ID"})
        elif not isinstance(params, dict):
            send(rid, error={"code": -32602, "message": "Expected an object"})
        elif method == "initialize":
            send(rid, result={"protocolVersion": "2025-06-18", "capabilities": {"tools": {}, "resources": {}},
                              "serverInfo": {"name": "standard-view", "version": "1.2.0"}})
        elif method == "ping":
            send(rid, result={})
        elif method == "tools/list":
            send(rid, result={"tools": [SHOW, WAIT]})
        elif method == "tools/call":
            self.call(rid, params)
        elif method == "resources/list":
            send(rid, result={"resources": [PAGE]})
        elif method == "resources/read":
            if params.get("uri") != URI:
                send(rid, error={"code": -32002, "message": "Resource not found"})
            else:
                html = Path(__file__).with_name("view.html").read_text(encoding="utf-8")
                send(rid, result={"contents": [{"uri": URI, "mimeType": PAGE["mimeType"], "text": html}]})
        else:
            send(rid, error={"code": -32601, "message": "Method not found"})


async def main():
    server = Server()
    loop = asyncio.get_running_loop()
    # Stdin pipes aren't selectable on Windows. Keep reading while timers run.
    while True:
        line = await loop.run_in_executor(None, sys.stdin.buffer.readline)
        if not line:
            return
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            send(None, error={"code": -32700, "message": "Parse error"})
            continue
        server.handle(request)


if __name__ == "__main__":
    asyncio.run(main())

"""Credential-free, stdlib-only MCP stdio fixture. No file or network tools."""
import json
import sys


TOOL = {
    "name": "echo",
    "description": "Return the supplied text unchanged.",
    "inputSchema": {"type": "object", "required": ["text"], "additionalProperties": False,
                    "properties": {"text": {"type": "string"}}},
}


def reply(request):
    if not isinstance(request, dict) or "id" not in request:
        return None  # Notifications (including notifications/initialized).
    response = {"jsonrpc": "2.0", "id": request["id"]}
    method = request.get("method")
    if method == "initialize":
        response["result"] = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                              "serverInfo": {"name": "standard-echo", "version": "1.0.0"}}
    elif method == "ping":
        response["result"] = {}
    elif method == "tools/list":
        response["result"] = {"tools": [TOOL]}
    elif method == "tools/call":
        params = request.get("params")
        args = params.get("arguments") if isinstance(params, dict) else None
        if (isinstance(args, dict) and params.get("name") == "echo" and set(args) == {"text"}
                and isinstance(args["text"], str)):
            response["result"] = {"content": [{"type": "text", "text": args["text"]}]}
        else:
            response["error"] = {"code": -32602, "message": "Expected echo with string argument text"}
    else:
        response["error"] = {"code": -32601, "message": "Method not found"}
    return response


if __name__ == "__main__":
    for line in sys.stdin.buffer:
        try:
            response = reply(json.loads(line))
        except (ValueError, RecursionError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            print(json.dumps(response), flush=True)

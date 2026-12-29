"""Local MCP App using only the Python 3 standard library."""
from decimal import Decimal
import json
from pathlib import Path
import sys

URI = "ui://sample-bar-chart/chart.html"
PAGE = {"uri": URI, "name": "条形图", "mimeType": "text/html;profile=mcp-app"}
ITEM = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "minLength": 1, "maxLength": 40},
        "value": {"type": "number", "minimum": 0, "maximum": 10**12},
    },
    "required": ["label", "value"],
    "additionalProperties": False,
}
TOOL = {
    "name": "show_bar_chart",
    "description": "画一张可切换数值和占比的条形图。按原顺序传入标题和 1 至 12 个非负数及其标签。",
    "inputSchema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 60},
            "items": {"type": "array", "minItems": 1, "maxItems": 12, "items": ITEM},
        },
        "required": ["title", "items"],
        "additionalProperties": False,
    },
    "_meta": {"ui": {"resourceUri": URI, "visibility": ["model"], "preferredDisplayMode": "panel"}},
}


def valid_text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def chart(args):
    if not isinstance(args, dict) or set(args) != {"title", "items"} or not valid_text(args["title"], 60):
        raise ValueError("请提供 1 至 60 字的标题和数据。")
    items = args["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= 12:
        raise ValueError("请提供 1 至 12 项数据。")
    for item in items:
        if not isinstance(item, dict) or set(item) != {"label", "value"} or not valid_text(item["label"], 40):
            raise ValueError("每项需要 1 至 40 字的标签和数值。")
        if type(item["value"]) not in (float, int) or not 0 <= item["value"] <= 10**12:
            raise ValueError("数值应在 0 到一万亿之间。")
    total = sum(Decimal(str(item["value"])) for item in items)
    return {"content": [{"type": "text", "text": f"共 {len(items)} 项，合计 {total:,}"}],
            "structuredContent": args}


def respond(method, params):
    if not isinstance(params, dict):
        return {"error": {"code": -32602, "message": "Expected an object"}}
    if method == "initialize":
        return {"result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}, "resources": {}},
                           "serverInfo": {"name": "sample-bar-chart", "version": "1.0.0"}}}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": [TOOL]}}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            return {"error": {"code": -32602, "message": "Unknown tool"}}
        try:
            return {"result": chart(params.get("arguments"))}
        except ValueError as exc:
            return {"result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]}}
    if method == "resources/list":
        return {"result": {"resources": [PAGE]}}
    if method == "resources/read":
        if params.get("uri") != URI:
            return {"error": {"code": -32002, "message": "Resource not found"}}
        try:
            html = Path(__file__).with_name("chart.html").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return {"error": {"code": -32603, "message": "Cannot read chart.html"}}
        return {"result": {"contents": [{"uri": URI, "mimeType": PAGE["mimeType"], "text": html}]}}
    return {"error": {"code": -32601, "message": "Method not found"}}


if __name__ == "__main__":
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            reply = {"id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            if not isinstance(request, dict) or "id" not in request:
                continue
            reply = {"id": request["id"], **respond(request.get("method"), request.get("params", {}))}
        print(json.dumps({"jsonrpc": "2.0", **reply}), flush=True)

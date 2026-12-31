"""Exercise the trusted tutorial chart over stdio. Never run against an unreviewed plugin."""
import argparse
import json
from pathlib import Path
import subprocess


def check(root, sample):
    def read(path):
        return json.loads((root / path).read_text(encoding="utf-8"))

    product = read("plugin.json")["extensions"]["com.raccoon"]
    if "ui" in product:
        ui = product["ui"]
        if type(ui.get("version")) is not int or ui["version"] != 1:
            raise ValueError("需要 ui.version 为 1。")
        [name] = [row["tool"] for row in ui["entries"] if row["placement"] == "panel"]
    else:
        [name] = [slot["tool"] for slot in product["slots"] if slot["type"] == "aux_pane"]
    [server] = read("mcp.json")["mcpServers"].values()
    if server["command"] not in ("python", "python3") or server["args"] != ["-I", "-S", "${PLUGIN_ROOT}/server.py"]:
        raise ValueError("仅支持本教程的 Python 图表示例，请按实际服务配置单独验证。")
    args = json.loads(sample.read_text(encoding="utf-8")) if sample else {"title": "本周订单", "items": [{"label": "周一", "value": 12}, {"label": "周二", "value": 8}]}
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                   "clientInfo": {"name": "chart-check", "version": "1.0.0"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "resources/list"},
        {"id": 4, "method": "tools/call", "params": {"name": name, "arguments": args}},
    ]
    # Ask for the actual URI advertised by the server, never assume the file path.
    def run(requests):
        data = "".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in requests)
        result = subprocess.run([server["command"], "-I", "-S", str(root / "server.py")],
                                input=data.encode(), capture_output=True, timeout=8, check=True)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        return {reply["id"]: reply.get("result") for reply in replies}

    replies = run(messages)
    tool = next((entry for entry in replies[2]["tools"] if entry["name"] == name), None)
    if tool is None:
        raise ValueError(f"服务未提供面板声明的工具 {name}。")
    uri = tool["_meta"]["ui"]["resourceUri"]
    if not uri.startswith("ui://") or not any(item["uri"] == uri for item in replies[3]["resources"]):
        raise ValueError("工具关联的界面资源与服务提供的资源不一致。")
    if replies[4].get("isError") or replies[4].get("structuredContent") != args:
        raise ValueError("工具没有返回对应的绘图数据。")
    page = run(messages[:2] + [{"id": 5, "method": "resources/read", "params": {"uri": uri}}])
    [resource] = page[5]["contents"]
    if (resource["uri"] != uri or resource["mimeType"] != "text/html;profile=mcp-app"
            or not resource["text"].strip()):
        raise ValueError("未能读取对应的 MCP App 页面。")
    print(f"{name} → {uri}，工具调用和页面读取成功。请在客户端验证显示、切换和重开。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--input", type=Path, help="JSON file with title and items for a custom chart")
    args = parser.parse_args()
    try:
        check(args.directory.resolve(), args.input)
    except (KeyError, TypeError, AttributeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.error(f"检查失败，请核对服务、工具名称、返回值和页面文件。{exc}")

"""Check the desktop conversation header independently of package discovery."""
import argparse
import json
from pathlib import Path
import re

ICONS = ("Activity", "Gauge", "Info", "ChartNoAxesCombined", "Plugin")
APP_FIELDS = {"server", "tool", "badgeTool", "width", "height"}


def check_copy(copy, label):
    for field, limit in (("title", 80), ("content", 512)):
        text = copy.get(field)
        if (not isinstance(text, str) or not text.strip()
                or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", text)
                or len(text.encode("utf-16-le")) > 2 * limit):
            raise ValueError(f"{label}.{field} 需为非空纯文本，不含控制字符，最多 {limit} 个 UTF-16 单元。")


def check(header):
    if not isinstance(header, dict):
        raise ValueError("conversationHeader 应为对象。")
    check_copy(header, "conversationHeader")
    extra = header.keys() - APP_FIELDS - {"title", "content", "icon", "locales", "resourceUri"}
    if extra:
        raise ValueError(f"标题栏不支持 {sorted(extra)}。")
    if header.get("icon", "Plugin") not in ICONS:
        raise ValueError(f"图标可选 {ICONS}。")
    locales = header.get("locales", {})
    if not isinstance(locales, dict) or locales.keys() - {"zh", "zh-TW", "en", "ja"}:
        raise ValueError("locales 支持 zh、zh-TW、en 和 ja。")
    for locale, copy in locales.items():
        if not isinstance(copy, dict) or set(copy) != {"title", "content"}:
            raise ValueError(f"locales.{locale} 需要且仅包含 title 和 content。")
        check_copy(copy, f"locales.{locale}")
    if "resourceUri" in header or APP_FIELDS & header.keys():
        uri = header.get("resourceUri")
        if (not isinstance(uri, str) or not re.fullmatch(r"ui://[^\s\x00-\x1f\x7f-\x9f\ud800-\udfff]+", uri)
                or len(uri.encode("utf-16-le")) > 4096):
            raise ValueError("动态面板需要有效的 ui:// resourceUri。")
    for field in ("server", "tool", "badgeTool"):
        if field in header and (not isinstance(header[field], str)
                                or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._+-]{0,127}", header[field])):
            raise ValueError(f"请检查 {field} 的名称。")
    for field, low, high in (("width", 300, 560), ("height", 240, 640)):
        if field in header and (type(header[field]) is not int or not low <= header[field] <= high):
            raise ValueError(f"{field} 需为 {low} 到 {high} 的整数。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        manifest = json.loads((args.directory / "plugin.json").read_text(encoding="utf-8"))
        check(manifest["extensions"]["com.raccoon"]["conversationHeader"])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(f"请检查 plugin.json 的标题栏声明。{exc}")
    print("标题栏字段检查通过。请在客户端核对显示和读数。")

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


def read_header(product):
    if "ui" not in product:
        return product["conversationHeader"]
    ui = product["ui"]
    if type(ui.get("version")) is not int or ui["version"] != 1 or len(ui["entries"]) > 32:
        raise ValueError("需要 ui.version 为 1，entries 最多 32 项。")
    [item] = [row for row in ui["entries"] if row["placement"] == "header"]
    header = {k: v for k, v in item.items() if k != "placement"}
    order = header.pop("order", 0)
    if type(order) is not int or abs(order) > 1000:
        raise ValueError("order 需要 -1000 至 1000 的整数。")
    if isinstance(header.get("title"), dict) or isinstance(header.get("content"), dict):
        if "locales" in header:
            raise ValueError("多语言对象不能同时提供 locales。")
        texts = {}
        for field in ("title", "content"):
            value = header[field]
            texts[field] = value if isinstance(value, dict) else {"zh": value}
            header[field] = texts[field]["zh"]
        languages = set(texts["title"]) | set(texts["content"])
        header["locales"] = {key: {k: v.get(key, v["zh"]) for k, v in texts.items()} for key in languages}
    return header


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
        check(read_header(manifest["extensions"]["com.raccoon"]))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        parser.error(f"请检查 plugin.json 的标题栏声明。{exc}")
    print("标题栏字段检查通过。请在客户端核对显示和读数。")

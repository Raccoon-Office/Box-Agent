"""Check local UI examples without running the plugin. Use the desktop for final rendering."""
import argparse
import json
from pathlib import Path
import re

from check_header import ICONS, check as check_header, read_header


def require(ok, message):
    if not ok:
        raise ValueError(message)


def title(value, limit=80):
    texts = value if isinstance(value, dict) else {"zh": value}
    require("zh" in texts and not texts.keys() - {"zh", "zh-TW", "en", "ja"}, "多语言文本须有 zh。")
    for text in texts.values():
        require(isinstance(text, str) and text.strip() and len(text.encode("utf-16-le")) <= limit * 2
                and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", text),
                f"请提供非空纯文本，最多 {limit} 个 UTF-16 单元。")


def integer(value):
    return type(value) is int and abs(value) <= 2**53 - 1


def variants(dialog):
    require(not dialog.keys() - {"type", "title", "description", "tool", "modes", "counts",
                                 "formats", "styles", "defaults", "customStyle"}
            and isinstance(dialog.get("customStyle", False), bool), "检查多方案设置字段。")
    defaults = dialog["defaults"]
    require(set(defaults) == {"mode", "count", "format", "blind", "seconds", "limit", "sharedStyle"}
            and isinstance(defaults["blind"], bool)
            and integer(defaults["seconds"]) and 30 <= defaults["seconds"] <= 7200
            and integer(defaults["limit"]) and 0 <= defaults["limit"] <= 50_000_000, "检查多方案默认设置。")
    for key, allowed in (("mode", {"models", "styles", "custom"}), ("count", range(2, 7)),
                         ("format", {"auto", "text", "report", "web", "slides"})):
        values = dialog[key + "s"]
        require(isinstance(values, list) and len(values) == len(set(values)) and defaults[key] in values
                and all(v in allowed for v in values)
                and (key != "count" or all(integer(v) for v in [*values, defaults[key]])),
                f"检查 {key} 选项与默认值。")
    styles = dialog["styles"]
    require(isinstance(styles, list) and 1 <= len(styles) <= 32
            and (dialog["modes"] == ["models"] or len(styles) >= max(dialog["counts"])), "检查风格数量。")
    values = []
    for item in styles:
        require(set(item) == {"label", "value"} and isinstance(item["value"], str), "检查风格选项。")
        title(item["label"])
        title(item["value"], 160)
        values.append(item["value"])
    require(len({v.strip() for v in values}) == len(values) and defaults["sharedStyle"] in values,
            "检查重复风格和默认风格。")


def form(dialog):
    fields = dialog["fields"]
    require(not dialog.keys() - {"type", "title", "description", "fields"}
            and isinstance(fields, list) and 1 <= len(fields) <= 16, "表单需要 1 至 16 个字段。")
    keys = set()
    for field in fields:
        key, kind = field["key"], field["type"]
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,47}", key)
                and key.lower() not in ("constructor", "prototype") and key not in keys, f"字段名无效或重复 {key}。")
        keys.add(key)
        title(field["label"])
        if "description" in field:
            title(field["description"], 300)
        extra = field.keys() - {"type", "key", "label", "default", "description"}
        value = field.get("default")
        if kind == "text":
            size = field["maxLength"]
            require(not extra - {"maxLength", "required"} and integer(size) and 1 <= size <= 1024
                    and isinstance(field.get("required", False), bool) and isinstance(field.get("default", ""), str)
                    and len(field.get("default", "").encode("utf-16-le")) <= 2 * size
                    and not re.search(r"[\x00-\x1f\x7f-\x9f]", field.get("default", "")), f"检查文本字段 {key}。")
        elif kind == "number":
            require(not extra - {"min", "max"} and all(integer(field[k]) for k in ("min", "max", "default"))
                    and field["min"] <= value <= field["max"], f"检查整数范围和默认值 {key}。")
        elif kind == "select":
            options = field["options"]
            require(extra == {"options"} and isinstance(options, list) and 1 <= len(options) <= 32, "需要 1 至 32 项。")
            choices = []
            for item in options:
                require(set(item) == {"label", "value"} and isinstance(item["value"], str), "选项需要 label 和 value。")
                title(item["label"])
                title(item["value"], 160)
                choices.append(item["value"])
            require(len({s.strip() for s in choices}) == len(choices) and value in choices, f"检查选项或默认值 {key}。")
        else:
            require(kind == "switch" and not extra and isinstance(value, bool), f"检查字段类型和默认值 {key}。")


def check(root):
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    require(manifest.get("$schema") == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "新入口需要 Agent Plugins 1.0.0 清单。")
    product = manifest["extensions"]["com.raccoon"]
    ui = product["ui"]
    rows = ui["entries"]
    require(type(ui["version"]) is int and ui["version"] == 1 and isinstance(rows, list)
            and 1 <= len(rows) <= 32, "需要 ui.version 为 1，entries 有 1 至 32 项。")
    skills, tools, linked, positions = set(), set(), set(), []
    for row in rows:
        position = row["placement"]
        order = row.get("order", 0)
        require(integer(order) and abs(order) <= 1000, "order 需要 -1000 至 1000 的整数。")
        title(row["title"])
        extra = row.keys() - {"title", "placement", "order", "icon"}
        if position == "header":
            require("header" not in positions, "每包只能配置一个标题栏。")
            check_header(read_header(product))
            positions.append("header")
        elif position == "panel":
            tool = row["tool"]
            require(extra == {"tool"} and row.get("icon", "Plugin") in ICONS, "检查 panel 的字段和图标。")
            require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+-]{0,127}", tool)
                    and tool.lower() not in ("__proto__", "prototype", "constructor")
                    and not re.fullmatch(r"mcp__.+__.+", tool) and tool not in tools, "面板须绑定唯一的原始工具名。")
            require(json.loads((root / "mcp.json").read_text(encoding="utf-8"))["mcpServers"], "面板需要本包的服务。")
            tools.add(tool)
            positions.append("panel")
        else:
            where = position if isinstance(position, list) else [position]
            require(1 <= len(where) <= 2 and all(p in ("menu", "toolbar") for p in where)
                    and len(set(where)) == len(where), "同一技能可选择 menu、toolbar 或同时选择两处，不能重复。")
            require(not extra - {"skill", "dialog"} and row.get("icon", "Plugin") in (
                "Plugin", "Columns2", "SlidersHorizontal", "FileText", "ListChecks"), "检查输入区的字段和图标。")
            skill = row["skill"]
            require(len(skill) <= 64 and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", skill)
                    and skill not in skills, "技能名无效或重复。两处入口请合并到同一行。")
            path = root / "skills" / skill / "SKILL.md"
            require(path.resolve() == path and path.is_file(), f"检查技能目录 {skill}。")
            body = path.read_text(encoding="utf-8").split("---", 2)
            require(len(body) == 3 and not body[0].strip() and re.search(
                rf"""(?m)^name:\s*['"]?{re.escape(skill)}['"]?\s*$""", body[1]), f"SKILL.md 的 name 与 {skill} 不一致。")
            skills.add(skill)
            positions.extend(where)
            if "dialog" in row:
                dialog = row["dialog"]
                if "title" in dialog:
                    title(dialog["title"])
                if "description" in dialog:
                    title(dialog["description"], 300)
                if dialog["type"] == "form":
                    form(dialog)
                else:
                    require(dialog["type"] == "variants" and dialog["tool"] not in linked, "检查弹窗类型或重复绑定。")
                    variants(dialog)
                    linked.add(dialog["tool"])
    require(linked <= tools, "variants 需要绑定本包声明的 panel 工具。")
    return positions


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        found = check(args.directory.resolve())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        parser.error(f"检查入口和绑定。{exc}")
    print("入口静态检查通过。位置为 " + "、".join(found) + "。工具、模型和实际显示仍需单独验证。")

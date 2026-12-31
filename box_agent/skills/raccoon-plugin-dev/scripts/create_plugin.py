"""Create an editable copy of one example. The last directory name is its new ID."""
import argparse
import json
from pathlib import Path, PureWindowsPath
import re
import zipfile

EXAMPLES = {"actions": "sample-meeting-actions", "stats": "sample-session-stats", "chart": "sample-bar-chart"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("example", choices=EXAMPLES)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--placements", nargs="+", choices=("menu", "toolbar", "header", "panel"),
                        help="选择一个或多个位置。默认使用模板中的全部入口。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--pack", type=Path, metavar="OUTPUT.zip", help="Package an edited example using its original file list")
    mode.add_argument("--zip", action="store_true", help="Also save the unmodified example as a ZIP")
    args = parser.parse_args()
    if args.placements:
        if args.pack:
            parser.error("重新打包保留当前清单。请先修改 plugin.json 再用 --pack。")
        if len(args.placements) != len(set(args.placements)):
            parser.error("入口位置不要重复。")
        if "panel" in args.placements and args.example != "chart":
            parser.error("右侧面板需要工具返回的交互页面。请选 chart 模板。")
    source = EXAMPLES[args.example]
    root = Path(__file__).resolve().parents[1] / "assets" / source
    target = args.directory
    name = target.name
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64:
        parser.error("目录名请使用小写英文和数字，单词间可用单个短横线，最多 64 个字符。")
    if PureWindowsPath(name).is_reserved() or name in {
        "browser", "video", "computer-use", "raccoon-usage-monitor", "constructor", "prototype",
    }:
        parser.error("该名称已保留，请换一个目录名。")
    archive = args.pack or target.with_suffix(".zip")
    if archive.suffix.lower() != ".zip" or target.resolve() in archive.resolve().parents:
        parser.error("ZIP 请放在插件目录外。")
    if (not args.pack and target.exists()) or ((args.zip or args.pack) and archive.exists()):
        parser.error("目标已存在，请换一个名称或在原目录里继续编辑。")

    paths = ["plugin.json", f"skills/{source}/SKILL.template.md"]
    if args.example == "chart":
        paths.extend(["mcp.json", "server.py", "chart.html"])
    files = {}
    for path in paths:
        relative = path.replace(source, name).replace("SKILL.template.md", "SKILL.md")
        if args.pack:
            current = target / relative
            if not current.is_file() or current.resolve() != target.resolve() / relative:
                parser.error(f"请检查文件是否缺失或为链接：{relative}")
            files[relative] = current.read_bytes()
        else:
            files[relative] = (root / path).read_text(encoding="utf-8").replace(source, name).encode("utf-8")

    if args.placements:
        manifest = json.loads(files["plugin.json"])
        product = manifest["extensions"]["com.raccoon"]
        rows = product["ui"]["entries"]
        selected = []
        controls = [p for p in args.placements if p in ("menu", "toolbar")]
        if controls:
            action = next(row for row in rows if "skill" in row)
            selected.append({**action, "placement": controls[0] if len(controls) == 1 else controls})
        if "header" in args.placements:
            selected.append(next((row for row in rows if row["placement"] == "header"), {
                "placement": "header", "title": product["displayName"], "content": manifest["description"],
            }))
        if "panel" in args.placements:
            selected.append(next(row for row in rows if row["placement"] == "panel"))
        product["ui"]["entries"] = selected
        files["plugin.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2)
                                .replace(chr(8232), "\\u2028") + "\n").encode("utf-8")

    if not args.pack:
        target.mkdir(parents=True)
        for relative, data in files.items():
            path = target / relative
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        print(target.resolve())
        for relative in files:
            print((target / relative).resolve())
    if args.zip or args.pack:
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as package:
            for relative, data in files.items():
                package.writestr(f"{name}/{relative}", data)
        print(archive.resolve())


if __name__ == "__main__":
    main()

"""List compact style candidates or print one complete template as JSON."""

import argparse
import json
import re
from pathlib import Path

DNA = Path(__file__).resolve().parents[1] / "references" / "visual_dna.json"
HEX = re.compile(r"#[0-9a-fA-F]{6}(?![0-9a-fA-F])")


def load_templates():
    profiles = json.loads(DNA.read_text(encoding="utf-8"))["templates"]
    return {item["template_id"]: item for item in profiles}


def swatches(description):
    return ",".join(HEX.findall(description)) or description


def main():
    templates = load_templates()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template_id", nargs="?", choices=templates, metavar="TEMPLATE_ID")
    args = parser.parse_args()
    if args.template_id is not None:
        print(json.dumps(templates[args.template_id], ensure_ascii=False, separators=(",", ":")))
        return

    print("template_id|industry_fit|mood_tone|visual_density|bg_main|accent")
    for template_id, item in templates.items():
        profile = item["profile"]
        palette = item["color_palette"]
        print(template_id, "、".join(profile["industry_fit"]), profile["mood_tone"],
              profile["visual_density"].partition("（")[0], swatches(palette["bg_main"]),
              swatches(palette["accent"]), sep="|")


if __name__ == "__main__":
    main()

"""Read web references without the slide layouts or decoration instructions."""

import argparse
import json
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "references" / "visual_dna.json"


def main() -> None:
    profiles = json.loads(SOURCE.read_text(encoding="utf-8"))["templates"]
    by_id = {item["template_id"]: item for item in profiles}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template_id", nargs="?", choices=by_id)
    name = parser.parse_args().template_id
    if name:
        item = by_id[name]
        result = {
            "mood": item["profile"]["mood_tone"],
            "palette": item["color_palette"],
            "typography": item["typography"],
        }
    else:
        result = {key: item["profile"]["mood_tone"] for key, item in by_id.items()}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

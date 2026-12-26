"""Check a generated page without executing it, loading assets or rendering it."""

import argparse
import json
import re
from html.parser import HTMLParser
from pathlib import Path

DNA = Path(__file__).resolve().parents[1] / "references" / "visual_dna.json"
HEX = re.compile(r"#[0-9a-fA-F]{6}(?![0-9a-fA-F])")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.classes = set()
        self.css = []
        self.references = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag in ("style", "script", "title", "template", "head"):
            self.hidden.append(tag)
        self.classes.update((fields.get("class") or "").split())
        self.css.append(fields.get("style") or "")
        resources = ("src", "poster", "href") if tag == "link" else ("src", "poster")
        for attr in resources:
            if fields.get(attr):
                self.references.append(fields[attr].strip())

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()

    def handle_data(self, data):
        if self.hidden and self.hidden[-1] == "style":
            self.css.append(data)
        elif not self.hidden:
            self.text.append(data)


def check(path, template, required, standalone, max_text_chars):
    page = Page()
    page.feed(path.read_text(encoding="utf-8"))
    page.close()
    text = " ".join("".join(page.text).split())
    css = "\n".join(page.css)
    errors = []
    if not text:
        errors.append("No body text found. Write the content in the HTML before checking.")
    print("Body text characters (normalized whitespace):", len(text))
    if max_text_chars is not None and len(text) > max_text_chars:
        errors.append(f"Shorten the body text to {max_text_chars} characters. HTML and CSS are excluded.")
    for phrase in required:
        if " ".join(phrase.split()) not in text:
            errors.append(f"Missing body text {phrase!r}. Check the wording and the selected file.")
    if standalone:
        refs = page.references + re.findall(r"""url\(\s*['"]?([^'")\s]+)""", css, re.I)
        if re.search(r"@import\b", css, re.I) or any(not ref.lower().startswith(("data:", "#")) for ref in refs):
            errors.append("Inline linked resources and CSS imports. Use local font fallbacks.")
    if template is None:
        return errors
    # Tokens may describe compound selectors. Never require each selector or
    # interpret descriptive typography and palette strings as exact CSS.
    tokens = set(template["decoration_tokens"]) & page.classes
    colors = {value.lower() for value in HEX.findall(" ".join(template["color_palette"].values()))}
    print("Matched decoration classes:", sorted(tokens))
    print("Matched palette hex values:", sorted(colors & {v.lower() for v in HEX.findall(css)}))
    print("Review type and spacing against:", template["typography"])
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("html", type=Path)
    parser.add_argument("template_id", nargs="?")
    parser.add_argument("--require", action="append", default=[], metavar="TEXT")
    parser.add_argument("--max-text-chars", type=int, help="limit body copy after whitespace normalization")
    parser.add_argument("--standalone", action="store_true", help="flag common non-embedded resources")
    args = parser.parse_args()
    template = None
    if args.template_id is not None:
        profiles = json.loads(DNA.read_text(encoding="utf-8"))["templates"]
        by_id = {item["template_id"]: item for item in profiles}
        if args.template_id not in by_id:
            parser.error("Unknown template_id. Choose one of " + ", ".join(by_id))
        template = by_id[args.template_id]
    try:
        errors = check(args.html, template, args.require, args.standalone, args.max_text_chars)
    except (OSError, UnicodeError) as exc:
        parser.error(f"Read the saved UTF-8 HTML from its project path. {exc}")
    if errors:
        parser.exit(1, "\n".join(errors) + "\n")
    print("Static content checks passed.")


if __name__ == "__main__":
    main()

"""Check a generated page without executing it, loading assets or rendering it."""

import argparse
import re
from html.parser import HTMLParser
from pathlib import Path

from template_catalog import HEX, load_templates

VOID_TAGS = set("area base br col embed hr img input link meta param source track wbr".split())
HEAD_TAGS = set("base link meta noscript script style template title".split())
TEXT_BREAKS = set(
    "address article aside blockquote br caption dd details div dl dt fieldset figcaption figure footer form "
    "h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section summary table td th tr ul".split()
)
# Common optional end tags in compact pages. A hidden sibling must not hide the next one.
IMPLICIT_END = {
    "p": TEXT_BREAKS - {"br", "caption", "td", "th", "tr"},
    "li": {"li"},
    "dt": {"dt", "dd"},
    "dd": {"dt", "dd"},
    "td": {"td", "th", "tr"},
    "th": {"td", "th", "tr"},
    "tr": {"tr"},
}
HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\s*(?:!\s*important\s*)?(?:;|$)", re.I
)
SRCSET_URL = re.compile(r"[^,\s]\S*")


def srcset_urls(value):
    # A URL can contain commas (especially data:). Skip descriptors after the URL.
    pos = 0
    while match := SRCSET_URL.search(value, pos):
        url = match.group()
        yield url.rstrip(",")
        pos = match.end()
        if not url.endswith(","):
            comma = value.find(",", pos)
            if comma < 0:
                return
            pos = comma + 1


def resource_urls(tag, fields):
    names = ["src", "poster"]
    if tag in ("link", "image", "use", "feimage"):
        names.extend(("href", "xlink:href"))
    elif tag == "object":
        names.append("data")
    for name in names:
        if fields.get(name):
            yield fields[name].strip()
    if tag in ("img", "source", "link"):
        name = "imagesrcset" if tag == "link" else "srcset"
        yield from srcset_urls(fields.get(name) or "")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.classes = set()
        self.css = []
        self.references = []
        self.stack = []  # (tag, hidden including ancestors)
        self.in_head = False

    @property
    def hidden(self):
        return bool(self.stack and self.stack[-1][1])

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        self.classes.update((fields.get("class") or "").split())
        style = fields.get("style") or ""
        self.css.append(style)
        # Hidden elements can still load resources.
        self.references.extend(resource_urls(tag, fields))

        if tag == "head":
            self.in_head = True
            return
        # Both </head> and <body> may be omitted before the first body element.
        if self.in_head and not self.hidden and tag not in HEAD_TAGS:
            self.in_head = False
        while self.stack and tag in IMPLICIT_END.get(self.stack[-1][0], ()):
            self.stack.pop()
        hidden = (
            self.hidden or tag in ("style", "script", "title", "template")
            or "hidden" in fields or HIDDEN_STYLE.search(style) is not None
        )
        if tag not in VOID_TAGS:
            self.stack.append((tag, hidden))
        if not hidden and not self.in_head and tag in TEXT_BREAKS:
            self.text.append(" ")

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False
            return
        for index in range(len(self.stack) - 1, -1, -1):
            opened, hidden = self.stack[index]
            if opened == tag:
                del self.stack[index:]
                if not hidden and not self.in_head and tag in TEXT_BREAKS:
                    self.text.append(" ")
                break

    def handle_data(self, data):
        if self.stack and self.stack[-1][0] == "style":
            self.css.append(data)
        elif not self.hidden and (not self.in_head or data.strip()):
            self.in_head = False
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
        by_id = load_templates()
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

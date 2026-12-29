"""Check UTF-8 dashboard HTML from stdin without executing JavaScript or loading assets."""

import re
import sys
from html.parser import HTMLParser

# Adapted from html-templates/scripts/check_html.py. Keep this Skill independently distributable.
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
    if tag == "link":
        rel = set((fields.get("rel") or "").lower().split())
        if rel and rel <= {"canonical", "author", "license", "help", "alternate"}:
            return
    if tag in ("link", "image", "use", "feimage", "script"):
        names.extend(("href", "xlink:href"))
    elif tag == "object":
        names.append("data")
    for name in names:
        if fields.get(name):
            yield fields[name].strip()
    if tag in ("img", "source", "link"):
        name = "imagesrcset" if tag == "link" else "srcset"
        yield from srcset_urls(fields.get(name) or "")


class Resources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.references = []
        self.css = []
        self.in_style = False

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        self.references.extend(resource_urls(tag, fields))
        if fields.get("style"):
            self.css.append(fields["style"])
        if tag == "style":
            self.in_style = True

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False

    def handle_data(self, data):
        if self.in_style:
            self.css.append(data)


# Skip comments and quoted CSS text, e.g. content: "url(example)".
CSS_REFERENCES = re.compile(
    r"""\/\*.*?\*\/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?P<import_rule>@import\b)|"""
    r"""\burl\(\s*['"]?(?P<url>[^'")\s]+)""",
    re.I | re.S,
)


def has_linked_resources(page):
    if any(not ref.lower().startswith(("data:", "#")) for ref in page.references):
        return True
    for style in page.css:
        for match in CSS_REFERENCES.finditer(style):
            if match["import_rule"] or (match["url"] and not match["url"].lower().startswith(("data:", "#"))):
                return True
    return False


if __name__ == "__main__":
    page = Resources()
    page.feed(sys.stdin.buffer.read().decode("utf-8"))
    page.close()
    if has_linked_resources(page):
        sys.exit("Inline linked resources and CSS imports. Use local font fallbacks.")

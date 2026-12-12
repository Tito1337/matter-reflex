"""Check repository documentation and the HA translation contract."""

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components/matter_reflex"


def keys(value, prefix=""):
    if isinstance(value, dict):
        for name, child in value.items():
            yield from keys(child, f"{prefix}.{name}")
    else:
        yield prefix


def test_translations_match_strings():
    expected = set(keys(json.loads((INTEGRATION / "strings.json").read_text())))
    for name in ("en", "fr"):
        strings = json.loads((INTEGRATION / f"translations/{name}.json").read_text())
        assert set(keys(strings)) == expected, name


def test_documentation_links():
    for pattern in ("*.md", "docs/*.md", "examples/*.md", "firmware/*.md", "tests/lab/**/*.md"):
        for doc in ROOT.glob(pattern):
            for link in re.findall(r"\]\(([^ )]+)\)", doc.read_text()):
                url = urlsplit(link)
                if url.scheme or url.netloc:
                    continue
                target = doc.parent / unquote(url.path) if url.path else doc
                assert target.exists(), (doc, link)
                if url.fragment and target.suffix == ".md":
                    titles = re.findall(r"^#+ (.+)$", target.read_text(), re.MULTILINE)
                    anchors = {re.sub(r"[^\w -]", "", t.lower()).replace(" ", "-") for t in titles}
                    assert unquote(url.fragment) in anchors, (doc, link)

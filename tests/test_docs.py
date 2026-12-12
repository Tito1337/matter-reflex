"""Check repository documentation and the HA translation contract."""

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components/matter_reflex"


def keys(value, prefix=""):
    if isinstance(value, dict):
        for name, child in value.items():
            yield from keys(child, f"{prefix}.{name}")
    else:
        yield prefix


def test_translations_match_strings():
    expected = set(
        keys(json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8")))
    )
    for name in ("en", "fr"):
        strings = json.loads(
            (INTEGRATION / f"translations/{name}.json").read_text(encoding="utf-8")
        )
        assert set(keys(strings)) == expected, name


def markdown_prose(text):
    """Exclude fenced examples from headings and links we validate."""
    fence = None
    lines = []
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence is None:
            if marker:
                fence = marker[1]
            else:
                lines.append(line)
        elif (
            marker
            and marker[1][0] == fence[0]
            and len(marker[1]) >= len(fence)
            and not marker[2].strip()
        ):
            fence = None
    return "\n".join(lines)


def heading_anchors(text):
    anchors = set()
    for title in re.findall(
        r"^ {0,3}#{1,6} +(.+)$", markdown_prose(text), re.MULTILINE
    ):
        title = re.sub(r"\s+#+\s*$", "", title)
        base = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        anchor = base
        suffix = 0
        while anchor in anchors:
            suffix += 1
            anchor = f"{base}-{suffix}"
        anchors.add(anchor)
    return anchors


def test_markdown_fences_and_duplicate_anchors():
    text = "# Café\n```md\n# Hidden\n[example](missing.md)\n````\n# Café\n~~~\n# Also hidden\n~~~\n# Café #\n"
    assert heading_anchors(text) == {"café", "café-1", "café-2"}
    assert "missing.md" not in markdown_prose(text)


def test_services_match_translations():
    services = yaml.safe_load(
        (INTEGRATION / "services.yaml").read_text(encoding="utf-8")
    )
    field = services["prepare_removal"]["fields"]["acknowledge_removed_peers"]
    assert "text" in field["selector"]  # Keep 64-bit node IDs lossless.
    paths = [
        INTEGRATION / "strings.json",
        *sorted((INTEGRATION / "translations").glob("*.json")),
    ]
    for path in paths:
        strings = json.loads(path.read_text(encoding="utf-8"))
        errors = strings["exceptions"]
        for key in ("invalid_acknowledgement", "commissioned_peer", "removal_timeout"):
            assert errors[key]["message"], (path, key)
        assert "{nodes}" in errors["removed_peers"]["message"], path
        translated = strings["services"]
        assert set(translated) == set(services), path
        for name, service in services.items():
            assert set(translated[name].get("fields", {})) == set(
                service.get("fields", {})
            ), (path, name)
            assert translated[name]["name"] and translated[name]["description"], (
                path,
                name,
            )
            for field in service.get("fields", {}):
                assert translated[name]["fields"][field]["name"], (path, name, field)
                assert translated[name]["fields"][field]["description"], (
                    path,
                    name,
                    field,
                )


def test_documentation_links():
    for pattern in (
        "*.md",
        "docs/*.md",
        "examples/*.md",
        "firmware/*.md",
        "tests/lab/**/*.md",
    ):
        for doc in ROOT.glob(pattern):
            for link in re.findall(
                r"\]\(([^ )]+)\)", markdown_prose(doc.read_text(encoding="utf-8"))
            ):
                url = urlsplit(link)
                if url.scheme or url.netloc:
                    continue
                target = doc.parent / unquote(url.path) if url.path else doc
                assert target.exists(), (doc, link)
                if url.fragment and target.suffix == ".md":
                    anchors = heading_anchors(target.read_text(encoding="utf-8"))
                    assert unquote(url.fragment) in anchors, (doc, link)

"""The public protocol edition (docs/protocol.md) stays equal to the code and to the canonical copy.

docs/protocol.md is published with the connector; the canonical copy is kept by Obsidio. The
wire content must not drift: every example frame, the close codes, the REST error statuses, the
metrics whitelist, the validation values and the "must never accept" list.

The checks against the code always run. The checks against the canonical copy run only where it
exists (it is not part of the public repository), so the public suite passes without it.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from agent import consent
from agent.feed import frames

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "docs" / "protocol.md"
CANONICAL = ROOT / "docs" / "agency-edition" / "protocol-v3.md"

needs_canonical = pytest.mark.skipif(
    not CANONICAL.exists(), reason="canonical protocol copy not in this tree (public export)"
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """The body under the first heading that starts with `heading`, up to the next heading of
    the same or a higher level."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(#+) (.*)$", line)
        if m and m.group(2).startswith(heading):
            level = len(m.group(1))
            body = []
            for nxt in lines[i + 1:]:
                h = re.match(r"^(#+) ", nxt)
                if h and len(h.group(1)) <= level:
                    break
                body.append(nxt)
            return "\n".join(body).strip()
    raise AssertionError(f"no heading {heading!r}")


def _block(text: str, bold_label: str) -> str:
    """The paragraph block that starts with a bold label (e.g. **Value types**), up to the next
    blank-line-separated bold label or heading."""
    start = text.index(f"**{bold_label}")
    rest = text[start:]
    m = re.search(r"\n\n(\*\*|#)", rest[2:])
    return rest if m is None else rest[: m.start() + 2]


def _json_blocks(text: str) -> list[str]:
    return [b.strip() for b in re.findall(r"```json\n(.*?)```", text, re.S)]


def _table_rows(text: str, first_cell: str) -> list[list[str]]:
    """Rows of every markdown table whose first cell matches the regex `first_cell`."""
    rows = []
    for line in text.splitlines():
        if line.startswith("|") and not re.match(r"^\|[-| ]+\|$", line):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if re.fullmatch(first_cell, cells[0]):
                rows.append(cells)
    return rows


def _close_codes(text: str) -> list[tuple[str, str]]:
    section = _section(text, "4.4 Close codes")
    return [(r[0], r[2]) for r in _table_rows(section, r"\d{4}(/\d{4})?")]


def _http_statuses(text: str) -> list[str]:
    block = _section(text, "4.3 REST")
    block = block[block.index("\nErrors:"):]  # the error table (not the health table)
    return [r[0] for r in _table_rows(block, r"`\d{3}`")]


def _whitelist(text: str) -> list[list[str]]:
    return _table_rows(text, r"`(google_ads|meta|tiktok|dv360)`")


def _spans(text: str) -> Counter[str]:
    return Counter(re.findall(r"`([^`]+)`", text))


# --- public edition against the code (always) ----------------------------------------------


def test_every_example_frame_has_exactly_the_fields_the_connector_accepts():
    seen = set()
    for block in _json_blocks(_text(PUBLIC)):
        try:
            frame = json.loads(block)
        except ValueError:
            continue  # REST envelopes with "…" placeholders
        ftype = frame.get("type")
        if ftype not in frames.FRAME_TYPES:
            continue
        seen.add(ftype)
        assert set(frame) == set(frames.FRAME_TYPES[ftype].model_fields), ftype
        for (parent, field), (model, is_list) in frames._NESTED.items():
            if parent == ftype:
                items = frame[field] if is_list else [frame[field]]
                for item in items:
                    assert set(item) == set(model.model_fields), (ftype, field)
                    if parent == "catalogue":
                        for ad in item["ads"]:
                            assert set(ad) == set(frames.CatalogueAd.model_fields)
    # every frame type with an example in the spec (catalogue included, in §5.1)
    assert seen == set(frames.FRAME_TYPES)


def test_the_metrics_whitelist_is_the_connectors():
    rows = _whitelist(_text(PUBLIC))
    table = {r[0].strip("`"): tuple(re.findall(r"`(\w+)`", r[1])) for r in rows}
    assert table == consent.PROTOCOL_METRICS


def test_the_public_edition_says_dry_run_is_on_by_default_and_the_version():
    text = _text(PUBLIC)
    assert "DRY_RUN is on by default" in _section(text, "8.9 DRY_RUN")
    assert '"protocol_version":"3.1"' in text and frames.PROTOCOL_VERSION == "3.1"


# --- public edition against the canonical copy (where it exists) ------------------------------


@needs_canonical
def test_example_frames_and_bodies_are_identical():
    assert _json_blocks(_text(PUBLIC)) == _json_blocks(_text(CANONICAL))


@needs_canonical
def test_close_codes_and_their_agent_behaviour_are_identical():
    public, canonical = _close_codes(_text(PUBLIC)), _close_codes(_text(CANONICAL))
    assert public == canonical and len(public) == 8


@needs_canonical
def test_rest_error_statuses_are_identical():
    public = _http_statuses(_text(PUBLIC))
    assert public == _http_statuses(_text(CANONICAL))
    assert public == ["`400`", "`401`", "`403`", "`426`", "`429`", "`503`"]


@needs_canonical
def test_the_metrics_whitelist_is_identical():
    assert _whitelist(_text(PUBLIC)) == _whitelist(_text(CANONICAL))


@needs_canonical
def test_the_never_accept_list_is_identical():
    assert _section(_text(PUBLIC), "10. The agent must never accept") == _section(
        _text(CANONICAL), "10. The agent must never accept")


@needs_canonical
@pytest.mark.parametrize("heading", ["8.1 Window intake", "8.4 Agent restart",
                                     "8.5 Feed silence", "7.2 Heartbeat timing"])
def test_agent_behaviour_sections_are_identical(heading):
    assert _section(_text(PUBLIC), heading) == _section(_text(CANONICAL), heading)


@needs_canonical
@pytest.mark.parametrize("label", ["Value types", "Row fields", "Also rejected with `400`",
                                   "Ownership and flight", "Sending cadence and limits",
                                   "Error body", "Truncation (REST)"])
def test_validation_values_are_identical(label):
    """Wording may lose internal annotations; every code span (names, regexes, types) stays."""
    public = _spans(_block(_text(PUBLIC), label))
    canonical = _spans(_block(_text(CANONICAL), label))
    assert public == canonical, (label, public - canonical, canonical - public)


@needs_canonical
@pytest.mark.parametrize("snippet", [
    "At most **1000 rows** per request",
    "a body of at most **2 MiB**",
    "a token bucket of **120 requests**, refilled at **240 per hour**",
    "Agents send metrics **every 6 hours**",
    "**Replay retention: 7 days.**",
    "Delay is `min(60 s, 1 s × 2^attempt) + random(0, 1 s)`",
    "After 2 failed WS connects",
    "**default 60 min**",
    "`granted_at` more than 5 minutes ahead of the feed clock",
    "**always accepted (`204`), forever**",
    "the feed **deletes the stored values of every metric not in the manifest, for that campaign**",
    "Any other client frame, or any extra field in these two, is a protocol error",
    "`obs_feed_<43 url-safe chars>`",
    "It is **never put in a query string**",
    "Pause that platform's untriggered entities **only if all of that platform's triggered "
    "enables succeeded**",
    "**At `ends_at`:** pause the triggered entities and re-enable the untriggered ones, "
    "regardless of the triggered pause result.",
])
def test_normative_sentences_are_in_both_copies(snippet):
    def flat(path: Path) -> str:  # line wrapping is not content
        return " ".join(_text(path).split())

    assert snippet in flat(PUBLIC)
    assert snippet in flat(CANONICAL)

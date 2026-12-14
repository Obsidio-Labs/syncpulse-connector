"""THIRD_PARTY_NOTICES.md lists exactly the pins of the three lock files, and every licence in
it is either a reviewed permissive licence or reviewed below with a reason.

A new or bumped pin with a copyleft (GPL / AGPL / LGPL / MPL / EPL / CDDL / EUPL / …), unknown
or non-standard licence fails here until someone reviews it and adds it to ``REVIEWED`` with a
reason. The file is regenerated from installed package metadata in the pinned Linux image."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOTICES = ROOT / "THIRD_PARTY_NOTICES.md"
LOCKS = ("requirements.lock", "requirements-build.lock", "requirements-dev.lock")

#: Permissive licences accepted without a review (SPDX ids).
PERMISSIVE = {"MIT", "MIT-0", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "PSF-2.0",
              "Python-2.0", "Unlicense", "0BSD", "Zlib"}

COPYLEFT = re.compile(r"\b(?:A?GPL|LGPL|MPL|EPL|CDDL|EUPL|OSL|CPL|SSPL|CC-BY-SA)", re.I)

#: Reviewed exceptions: package → (licence as listed, version reviewed, reason).
REVIEWED = {
    "certifi": ("MPL-2.0", "2026.5.20",
                "Mozilla's CA bundle, used unmodified (requests / httpx trust store). MPL-2.0 is "
                "file-level copyleft: it applies to changes of certifi's own files, which we "
                "never make; its source is public at the project URL."),
    "pathspec": ("MPL-2.0", "1.1.1",
                 "build-only (hatchling's file matcher, in requirements-build.lock); never in the "
                 "image or the connector; used unmodified."),
}


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for lock in LOCKS:
        for line in (ROOT / lock).read_text(encoding="utf-8").splitlines():
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)", line)
            if m:
                pins[m.group(1).lower().replace("_", "-")] = m.group(2)
    return pins


def _listed() -> dict[str, tuple[str, str]]:
    text = NOTICES.read_text(encoding="utf-8")
    section = text.split("## Python packages", 1)[1]
    rows = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and cells[0] not in ("Package", "---"):
            rows[cells[0]] = (cells[1], cells[2])
    return rows


def _ok(licence: str) -> bool:
    """An SPDX expression is acceptable when, for some OR branch, every id is permissive."""
    return any(all(t.strip("() ") in PERMISSIVE for t in re.split(r"\s+AND\s+", branch))
               for branch in re.split(r"\s+OR\s+", licence))


def test_the_notices_list_exactly_the_lock_pins():
    pins, listed = _pins(), _listed()
    assert {k: v for k, (v, _) in listed.items()} == pins


@pytest.mark.parametrize("name", sorted(_pins()))
def test_every_licence_is_permissive_or_reviewed(name):
    version, licence = _listed()[name]
    if name in REVIEWED:
        reviewed_licence, reviewed_version, reason = REVIEWED[name]
        assert reason and licence == reviewed_licence and version == reviewed_version, (
            f"{name} {version} ({licence}) changed since the review: review it again")
        return
    assert licence not in ("", "UNKNOWN"), f"{name}: unknown licence"
    assert not COPYLEFT.search(licence), f"{name}: copyleft licence {licence} needs a review"
    assert _ok(licence), f"{name}: non-standard licence {licence!r} needs a review"


def test_every_review_is_still_needed():
    listed = _listed()
    for name in REVIEWED:
        assert name in listed, f"{name} is no longer pinned: drop its review"


def test_the_guard_refuses_copyleft_and_unknown():
    assert not _ok("GPL-3.0-only") and COPYLEFT.search("LGPL-2.1-or-later")
    assert not _ok("UNKNOWN") and not _ok("Some Custom Licence")
    assert _ok("Apache-2.0 OR BSD-3-Clause") and not _ok("MIT AND GPL-2.0-only")


def test_bundled_components_are_listed():
    text = NOTICES.read_text(encoding="utf-8")
    assert "| htmx | 1.9.12 | BSD-2-Clause |" in text
    assert 'version:"1.9.12"' in (ROOT / "agent/ui/static/htmx.min.js").read_text(encoding="utf-8")
    assert "| tini | 0.19.0 | MIT |" in text
    assert "/tini/releases/download/v0.19.0/" in (ROOT / "Dockerfile").read_text(encoding="utf-8")

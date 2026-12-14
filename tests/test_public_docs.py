"""The public customer docs: links resolve inside the public tree, the egress list matches the
code, the test names cited as evidence exist, and nothing internal leaks.

The public docs are what an agency's IT and legal reviewers read. They are published with the
connector, without the internal project folder, so a link into it would be dead; and every claim
in docs/TRANSPARENCY.md that cites a test must cite one that exists.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from agent.config import DEFAULT_FEED_URL
from agent.net import egress

ROOT = Path(__file__).resolve().parents[1]

PUBLIC_DOCS = [
    "README.md",
    "SETUP.md",
    "SECURITY.md",
    "BUILDING.md",
    "docs/TRANSPARENCY.md",
    "docs/protocol.md",
    "docs/docker.md",
    "deploy/gcp/README.md",
    "deploy/gcp/tutorial.md",
    "CHANGELOG.md",
    "THIRD_PARTY_NOTICES.md",
]

#: Paths that are not published (internal docs and tooling, the E2E harness).
NOT_PUBLISHED = ("docs/agency-edition", "docs/RELEASING.md", "CLAUDE.md", ".claude",
                 "tests/e2e", "tests/internal")


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _slug(heading: str) -> str:
    """GitHub's heading anchor: lower case, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"[`*_]", "", heading.strip().lower())
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(rel: str) -> set[str]:
    out, seen = set(), {}
    inside = False
    for line in _read(rel).splitlines():
        if line.startswith("```"):
            inside = not inside
            continue
        m = None if inside else re.match(r"^#{1,6} (.+)$", line)
        if m:
            slug = _slug(m.group(1))
            n = seen.get(slug, 0)
            out.add(slug if n == 0 else f"{slug}-{n}")
            seen[slug] = n + 1
    return out


def _links(rel: str) -> list[str]:
    text = re.sub(r"```.*?```", "", _read(rel), flags=re.S)
    return re.findall(r"\]\(([^)\s]+)\)", text)


@pytest.mark.parametrize("doc", PUBLIC_DOCS)
def test_links_resolve_to_published_files_and_anchors(doc):
    for target in _links(doc):
        if re.match(r"^(https?|mailto):", target):
            continue
        path, _, anchor = target.partition("#")
        dest = (ROOT / doc).parent / path if path else ROOT / doc
        dest = dest.resolve()
        assert dest.exists(), (doc, target)
        rel = dest.relative_to(ROOT).as_posix()
        assert not any(rel == p or rel.startswith(p + "/") for p in NOT_PUBLISHED), (doc, target)
        if anchor and dest.suffix == ".md":
            assert anchor in _anchors(rel), (doc, target)


def test_readme_points_at_the_customer_docs():
    readme = _read("README.md")
    for target in ("SETUP.md", "docs/TRANSPARENCY.md", "docs/protocol.md", "BUILDING.md",
                   "SECURITY.md", "docs/docker.md"):
        assert f"]({target})" in readme, target


def test_the_transparency_egress_list_is_exactly_the_allowlist():
    text = _read("docs/TRANSPARENCY.md")
    block = re.search(r"<!-- egress-allowlist:start -->(.*?)<!-- egress-allowlist:end -->",
                      text, re.S)
    assert block, "TRANSPARENCY.md lost its egress-allowlist markers"
    listed = set(re.findall(r"^- `([a-z0-9.-]+)`", block.group(1), re.M))
    feed_host = re.match(r"https://([^/:]+)", DEFAULT_FEED_URL).group(1)
    assert listed == set(egress.PLATFORM_HOSTS) | {feed_host}


def _defined_tests() -> set[str]:
    names = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        names |= set(re.findall(r"^\s*(?:async )?def (test_\w+)", path.read_text(
            encoding="utf-8"), re.M))
    return names


def test_every_test_cited_in_the_transparency_page_exists():
    """A claim's **Check:** may cite tests; each cited file and test name must exist (and the
    E2E harness, which is not published, is never cited)."""
    text = _read("docs/TRANSPARENCY.md")
    files = set(re.findall(r"`(tests/[\w/]+\.py)", text))
    assert files
    for f in files:
        assert (ROOT / f).exists(), f
        assert not f.startswith("tests/e2e"), f
    cited = set(re.findall(r"\b(test_\w+)\b", text)) - {Path(f).stem for f in files}
    cited = {c for c in cited if not (ROOT / "tests" / f"{c}.py").exists()}
    assert len(cited) > 20
    missing = cited - _defined_tests()
    assert not missing, missing


# --- nothing internal ---------------------------------------------------------------------

#: Internal markers that must never appear in a public doc.
FORBIDDEN_PATTERNS = {
    "decision reference": r"\bH\d{1,3}\b|\b[DOP]-\d+\b",
    "stage reference": r"\b[Ss]tage \d|\bstage-\d|\b6-(?:i|ii|iii|iv|v|vi|vii|viii|ix)\b",
    "internal folder": r"agency-edition|RELEASING\.md|CLAUDE\.md",
    "previous product": r"Privacy Agent|\bv1\b|obs_agent_",
    "tooling trace": r"\bClaude\b|Co-Authored-By",
}

#: sha256 prefixes of names that must not appear (client, agency and person names, internal
#: project and host names). Hashed so this file doesn't publish them either.
FORBIDDEN_NAME_HASHES = {
    "8dbb1fe7268af062", "50794892bdcc42e6", "712739d2658cd5ca", "8519efa7526e4410",
    "54fa0ac6fb7ba4b0", "8128aa9710e45fcb", "83aee2471a0433a3", "27fb2c3bca66d215",
    "8d69eac583367b7e", "39ba2fd28c5288c0", "b62012ce614851a3", "b99731576494b2d5",
    "afed696c1ee02546", "3044fd01a32f0dbf", "e2c4926067a18efa", "3a8c828e31af8955",
    "8c8a8fa3e9b9f658", "e8a2ceb2a2442bdf", "a95dfd6efa60e6c6",
}

#: Long numbers allowed in public docs: an obvious placeholder and Google Cloud's own rule
#: priorities. Anything else with 9+ digits looks like an account or campaign id.
ALLOWED_LONG_NUMBERS = {"1234567890", "2147483644", "2147483647"}

ALLOWED_EMAILS = {"security@obsidiolabs.com"}


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


@pytest.mark.parametrize("doc", PUBLIC_DOCS)
@pytest.mark.parametrize("label", sorted(FORBIDDEN_PATTERNS))
def test_no_internal_markers(doc, label):
    hits = re.findall(rf".{{0,30}}(?:{FORBIDDEN_PATTERNS[label]}).{{0,30}}", _read(doc))
    assert not hits, (doc, label, hits)


@pytest.mark.parametrize("doc", PUBLIC_DOCS)
def test_no_internal_names(doc):
    tokens = re.findall(r"[a-z0-9][a-z0-9_.'-]*[a-z0-9']|[a-z0-9]", _read(doc).lower())
    grams = set(tokens)
    grams |= {" ".join(tokens[i:i + 2]) for i in range(len(tokens) - 1)}
    grams |= {" ".join(tokens[i:i + 3]) for i in range(len(tokens) - 2)}
    hits = {g for g in grams if _hash(g) in FORBIDDEN_NAME_HASHES}
    assert not hits, (doc, sorted(hits))


@pytest.mark.parametrize("doc", PUBLIC_DOCS)
def test_no_ids_emails_or_internal_hosts(doc):
    text = _read(doc)
    numbers = set(re.findall(r"(?<![0-9A-Za-z])\d{9,}(?![0-9A-Za-z])", text))
    assert numbers <= ALLOWED_LONG_NUMBERS, (doc, numbers - ALLOWED_LONG_NUMBERS)
    for email in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text):
        assert email in ALLOWED_EMAILS or email.endswith("@example.com"), (doc, email)
    for host in re.findall(r"\b((?:[a-z0-9-]+\.)*obsidiolabs\.com)\b", text):
        assert host == "feed.obsidiolabs.com" or f"security@{host}" in text, (doc, host)


def test_the_scan_catches_what_it_should():
    """The patterns above are not vacuous."""
    for label, sample in [("decision reference", "see H117"), ("decision reference", "D-10"),
                          ("stage reference", "Stage 6"), ("stage reference", "in 6-vi"),
                          ("internal folder", "docs/agency-edition/x"),
                          ("previous product", "the v1 agent")]:
        assert re.search(FORBIDDEN_PATTERNS[label], sample), (label, sample)
    assert len(FORBIDDEN_NAME_HASHES) == 19

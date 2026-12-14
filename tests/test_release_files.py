"""Release inputs and the release workflow: offline checks only.

The image must be rebuildable from pinned inputs (base image and Dockerfile frontend by
digest, every Python package by version and hash, tini by checksum) with the runtime
behaviour unchanged, and the release workflow must only ever run in the public repository.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
PROXY_DOCKERFILE = (ROOT / "deploy" / "ui-proxy" / "Dockerfile").read_text(encoding="utf-8")
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "release.yml"
WORKFLOW = WORKFLOW_PATH.read_text(encoding="utf-8")
PUBLIC_REPO = "Obsidio-Labs/syncpulse-connector"
LOCKS = ("requirements.lock", "requirements-dev.lock", "requirements-build.lock")
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+) \\$")
_DIGEST = r"@sha256:[0-9a-f]{64}"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pins(lock: str) -> dict[str, str]:
    """name -> version; asserts every requirement line is a hashed exact pin."""
    pins: dict[str, str] = {}
    lines = (ROOT / lock).read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if not line or line.startswith((" ", "#")):
            continue
        m = _PIN.match(line)
        assert m, f"{lock}: not an exact pin with hashes: {line!r}"
        assert i + 1 < len(lines) and lines[i + 1].strip().startswith("--hash=sha256:"), (
            f"{lock}: {m[1]} has no hash"
        )
        pins[_norm(m[1])] = m[2]
    assert pins, lock
    return pins


def _requirement_names(specs: list[str]) -> set[str]:
    return {_norm(re.split(r"[<>=!~;\[ ]", s, maxsplit=1)[0]) for s in specs}


# ── Dockerfile: pinned inputs ────────────────────────────────────────────────────────

def test_dockerfile_frontend_and_base_images_are_pinned_by_digest():
    assert re.match(rf"# syntax=docker/dockerfile:[0-9.]+{_DIGEST}\n", DOCKERFILE)
    froms = re.findall(r"^FROM (\S+)", DOCKERFILE, re.M)
    assert len(froms) == 2
    for image in froms:
        assert re.fullmatch(rf"python:3\.12\.\d+-slim-[a-z]+{_DIGEST}", image), image
    assert len(set(froms)) == 1, "builder and runtime use the same base"


def test_ui_proxy_base_image_is_pinned_by_digest_too():
    froms = re.findall(r"^FROM (\S+)", PROXY_DOCKERFILE, re.M)
    assert froms == re.findall(r"^FROM (\S+) AS builder", DOCKERFILE, re.M)


def test_python_packages_install_only_from_the_hashed_locks():
    installs = re.findall(r"pip install[^\n]*", DOCKERFILE)
    assert installs, "no pip install found"
    for line in installs:
        hashed = "--require-hashes -r requirements" in line
        own_wheel = "--no-deps --no-index /wheels/" in line
        assert hashed or own_wheel, line
    assert "pip wheel --no-deps --no-build-isolation" in DOCKERFILE
    assert 'pip install ".' not in DOCKERFILE and "pip install ." not in DOCKERFILE


def test_tini_is_the_checksummed_release_binary_and_there_is_no_apt():
    assert "apt-get" not in DOCKERFILE
    m = re.search(
        r"ADD --checksum=sha256:([0-9a-f]{64})[^\n]*\n"
        r"(?:\s+--[^\n]*\n)*\s+(https://\S+) /usr/bin/tini",
        DOCKERFILE,
    )
    assert m, "tini must come from ADD --checksum"
    assert m[2] == "https://github.com/krallin/tini/releases/download/v0.19.0/tini-static-amd64"


def test_runtime_behaviour_is_unchanged():
    """User, state location, health check, init and command stay as they were."""
    runtime = DOCKERFILE.split(" AS runtime", 1)[1]
    for line in (
        "USER appuser",
        "useradd --system --uid 10001",
        "OBSIDIO_STORE_DIR=/data/store",
        "OBSIDIO_UI_BIND=0.0.0.0",
        "WORKDIR /data",
        'VOLUME ["/data"]',
        "EXPOSE 8181",
        "HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3",
        "http://127.0.0.1:8181/healthz",
        'ENTRYPOINT ["/usr/bin/tini", "--"]',
        'CMD ["python", "-m", "agent.main"]',
    ):
        assert line in runtime, line
    assert "OBSIDIO_DRY_RUN" not in DOCKERFILE, "DRY_RUN keeps its default (true)"
    assert "ARG SOURCE_DATE_EPOCH" in runtime


# ── Lock files ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("lock", LOCKS)
def test_every_lock_line_is_an_exact_pin_with_hashes(lock):
    _pins(lock)


def test_the_runtime_lock_covers_every_dependency_and_the_connectors_extra():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    needed = _requirement_names(project["dependencies"]
                                + project["optional-dependencies"]["connectors"])
    assert needed <= set(_pins("requirements.lock")), needed - set(_pins("requirements.lock"))
    dev = _requirement_names(project["optional-dependencies"]["dev"])
    assert dev.isdisjoint(_pins("requirements.lock")), "test tools stay out of the image"
    assert dev <= set(_pins("requirements-dev.lock"))


def test_the_build_lock_holds_the_build_backend():
    build = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["build-system"]
    assert _requirement_names(build["requires"]) <= set(_pins("requirements-build.lock"))


def test_the_locks_agree_with_each_other():
    """CI installs the build and dev locks together, and the image is the runtime lock:
    a package pinned in two locks has one version, and the dev lock contains the runtime
    lock (tests run against the image's exact package set)."""
    runtime, dev, build = (_pins(lock) for lock in LOCKS)
    for name, version in runtime.items():
        assert dev.get(name) == version, f"{name}: runtime {version}, dev {dev.get(name)}"
    for name in set(dev) & set(build):
        assert dev[name] == build[name], f"{name}: dev {dev[name]}, build {build[name]}"


def test_version_mirrors_agree():
    version = re.search(r'__version__ = "([^"]+)"',
                        (ROOT / "agent" / "__init__.py").read_text(encoding="utf-8"))[1]
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == version
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert re.search(rf"^    image: syncpulse-connector:{re.escape(version)}$", compose, re.M), (
        "the release workflow rewrites exactly this line to the digest"
    )


# ── Release workflow ─────────────────────────────────────────────────────────────────

def _jobs() -> dict[str, str]:
    """Job name -> its text (top-level keys under `jobs:`)."""
    body = WORKFLOW.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z][a-z0-9_-]*):\n", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_every_job_is_guarded_to_the_public_repository():
    jobs = _jobs()
    assert set(jobs) == {"test", "images", "release"}
    for name, text in jobs.items():
        assert f"    if: github.repository == '{PUBLIC_REPO}'\n" in text, name


def test_workflow_runs_only_on_version_tags_and_starts_with_no_permissions():
    assert re.search(r'^on:\n  push:\n    tags: \["v\*"\]\n\n', WORKFLOW, re.M)
    assert "pull_request" not in WORKFLOW and "workflow_dispatch" not in WORKFLOW
    assert re.search(r"^permissions: \{\}$", WORKFLOW, re.M)


def test_oidc_token_only_where_signing_happens():
    jobs = _jobs()
    assert "id-token: write" not in jobs["test"]
    assert "packages: write" not in jobs["test"] and "packages: write" not in jobs["release"]
    assert "id-token: write" in jobs["images"] and "id-token: write" in jobs["release"]


def test_every_action_is_pinned_by_full_commit_sha():
    uses = re.findall(r"uses: (\S+)", WORKFLOW)
    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), ref


def test_checkout_never_persists_the_token():
    checkouts = WORKFLOW.count("uses: actions/checkout@")
    assert checkouts == WORKFLOW.count("persist-credentials: false") == 3


def test_workflow_builds_amd64_only_signs_attests_and_checks_the_sbom():
    assert "platforms: linux/amd64" in WORKFLOW and "arm64" not in WORKFLOW
    for needle in (
        'cosign sign --yes "${IMAGE_NS}/${IMAGE}@${DIGEST}"',
        "cosign attest --yes --type spdxjson",
        "cosign attest --yes --type slsaprovenance1 --predicate provenance.json",
        "actions/attest-build-provenance@",
        "push-to-registry: true",
        "scripts/check_sbom_lock.py sbom.spdx.json requirements.lock",
        "cosign sign-blob --yes --bundle",
        "IMAGE_NS: ghcr.io/obsidio-labs",
        "--require-hashes -r requirements-dev.lock",
        "python -m pytest",
    ):
        assert needle in WORKFLOW, needle
    assert "--key" not in WORKFLOW, "release signing is keyless"


def test_provenance_works_in_a_private_repository_too():
    """GitHub's artifact attestations need Enterprise in a private repository: the SLSA
    provenance is a keyless cosign attestation, always; GitHub's one only while public."""
    jobs = _jobs()
    images = jobs["images"]
    step = images.split("- name: GitHub artifact attestation (public repository only)\n", 1)[1]
    assert step.startswith("        if: ${{ !github.event.repository.private }}\n"
                           "        uses: actions/attest-build-provenance@")
    for job in ("images", "release"):
        assert "verify-attestation" in jobs[job] and "--type slsaprovenance1" in jobs[job], job
    for text in (images, jobs["release"]):
        for line in [ln for ln in text.splitlines() if "gh attestation verify" in ln]:
            block = text.split(line, 1)[0].rsplit("\n", 2)[-2]
            assert 'if [ "$REPO_PRIVATE" != "true" ]; then' in block, line
    assert jobs["images"].count("REPO_PRIVATE: ${{ github.event.repository.private }}") == 1
    assert jobs["release"].count("REPO_PRIVATE: ${{ github.event.repository.private }}") == 1


def test_release_notes_carry_the_values_the_install_asks_for():
    release = _jobs()["release"]
    for needle in ('echo "## Release details for Cloud Shell"',
                   'echo "export VERSION=\\"${version}\\""',
                   'echo "export CONNECTOR_DIGEST=\\"${CONNECTOR_DIGEST}\\""',
                   'echo "export PROXY_DIGEST=\\"${PROXY_DIGEST}\\""',
                   './deploy/gcp/install.sh --project="$PROJECT" --version="$VERSION" '
                   '--connector-digest="$CONNECTOR_DIGEST" --proxy-digest="$PROXY_DIGEST"'):
        assert needle in release, needle
    notes = release.split("- name: Release notes", 1)[1].split("- name: Publish", 1)[0]
    assert "\\\n" not in notes.replace('\\"', ""), "no line continuations in the notes"


def test_run_scripts_take_expressions_through_env_not_inline():
    """No `${{ … }}` inside a run: script (script injection); only in `with:` / `env:`."""
    for block in re.findall(r"run: \|\n((?:          .*\n|\n)+)|run: (.*)\n", WORKFLOW):
        script = block[0] or block[1]
        assert "${{" not in script, script

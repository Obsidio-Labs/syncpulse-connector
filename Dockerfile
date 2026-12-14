# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# ─────────────────────────────────────────────────────────────────────────────
# SyncPulse Connector (SyncPulse Agency Edition, by Obsidio Labs): runtime image.
#
# Two-stage build:
#   - builder: compiles the connector + its dependencies into a self-contained venv,
#     including the optional [connectors] extra (google-ads) for the Google Ads
#     connector. Meta, DV360 and TikTok use httpx (a core dependency).
#   - runtime: a slim image carrying ONLY the venv + tini, run as a non-root user.
#
# Rebuildable inputs (every one pinned; BUILDING.md):
#   - the Dockerfile frontend (line 1) and the base image, by digest;
#   - every Python package, by version AND hash: requirements.lock (runtime +
#     [connectors]) and requirements-build.lock (the build backend), installed with
#     --require-hashes; nothing is resolved at build time;
#   - tini, the release's static binary, checked against its sha256 (no apt);
#   - SOURCE_DATE_EPOCH (build arg) for timestamps. Bit-for-bit reproducibility is not
#     promised; "rebuild from the tag, get the same package set" is (compare SBOMs).
#
# ALL persistent state lives under the single mounted volume at /data (see
# docker-compose.yml), in the store directory /data/store:
#   - the encrypted store (*.enc: the feed key and platform credentials), its per-install
#     .salt and the auto-generated .keyfile that derives the at-rest key;
#   - ui_admin.json (the admin-password hash);
#   - connector.db (mappings, windows, activity log, metrics);
#   - .agent.lock (single-instance lock) and, on a fresh install, setup_token.
# There is no operator store passphrase; the keyfile is created on first run on the
# volume. The setup wizard saves the feed key into the encrypted store, so nothing but
# container env is needed to boot. Python resolves the default store dir (and a .env, if
# one is ever placed there) CWD-relative, so making WORKDIR the volume mount (/data)
# lands every persistent file on the volume with no application changes.
# ─────────────────────────────────────────────────────────────────────────────

# Python 3.12 (the project's requires-python>=3.12 and ruff target-version), Debian
# trixie slim. The tag is for humans; the digest is what is built. Bump both together.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

ARG SOURCE_DATE_EPOCH

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /src
COPY requirements.lock requirements-build.lock ./

# The build backend (hatchling) goes into the builder's system Python only: it builds
# the connector's wheel below and never reaches the runtime image.
RUN pip install --require-hashes -r requirements-build.lock

# The runtime dependencies (+ [connectors]) into an isolated venv we copy wholesale
# into the runtime stage. --require-hashes: every package must match the lock.
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --require-hashes -r requirements.lock

# Copy only what the wheel build needs (pyproject reads README.md for its long
# description and LICENSE for license-files). The `agent` package carries its own UI
# templates/static, bundled by hatchling, so no extra data-file wiring is required.
COPY pyproject.toml README.md LICENSE ./
COPY agent ./agent

# Build the connector's wheel with the locked backend (no build isolation, so nothing
# is fetched), then install it into the venv with no dependency resolution: its
# dependencies are exactly the locked set installed above.
RUN pip wheel --no-deps --no-build-isolation --wheel-dir /wheels . \
 && /opt/venv/bin/pip install --no-deps --no-index /wheels/*.whl

# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

ARG SOURCE_DATE_EPOCH

# tini: a minimal init for PID 1. It forwards SIGTERM/SIGINT to the connector (which
# installs asyncio signal handlers for graceful shutdown) and reaps any zombies —
# so `docker stop` is a clean shutdown, not a 10s-timeout SIGKILL. It also covers
# the narrow startup window before the connector installs its own handlers.
# The release's static binary (v0.19.0), checked against its sha256 (equal to the
# release's tini-static-amd64.sha256sum; its GPG signature verified when pinned). amd64 only.
ADD --checksum=sha256:c5b0666b4cb676901f90dfcb37106783c5fe2077b04590973b885950611b30ee \
    --chmod=0755 \
    https://github.com/krallin/tini/releases/download/v0.19.0/tini-static-amd64 /usr/bin/tini

# Bring over the prebuilt venv only — no compilers, no pip cache, no build context.
COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    # Persistent state location (all on the /data volume). UI binds 0.0.0.0 INSIDE
    # the container; the host side maps 127.0.0.1:8181 only (see docker-compose.yml)
    # so the net posture matches bare-metal loopback: reachable from this machine's
    # browser, never from the network.
    OBSIDIO_STORE_DIR=/data/store \
    OBSIDIO_UI_BIND=0.0.0.0 \
    OBSIDIO_UI_PORT=8181

# Non-root runtime user. Pre-create and own /data so a fresh *named volume* mounted
# there inherits appuser ownership (Docker copies the image directory's ownership
# into an empty named volume), so the connector can write its store there.
RUN useradd --system --uid 10001 --create-home --home-dir /home/appuser appuser \
 && mkdir -p /data \
 && chown -R appuser:appuser /data

USER appuser

# WORKDIR is the volume mount: pydantic-settings reads `.env` from the CWD, so a `.env`,
# if one is ever placed there, sits on the persistent volume. The store, salt, keyfile,
# admin record, connector.db and lock sit under OBSIDIO_STORE_DIR (/data/store), also on
# the volume: the keyfile is generated there on first run, so the at-rest key persists
# across restarts with no re-entry.
WORKDIR /data
VOLUME ["/data"]

EXPOSE 8181

# Liveness: the UI's public /healthz returns 200 without auth. Lets `docker ps`
# show health and gives the operator a clear signal the connector is up.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8181/healthz', timeout=3).status==200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "agent.main"]

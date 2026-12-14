# Building the SyncPulse Connector from source

You don't have to trust our images: you can build the connector yourself from the tagged
source and check that you get the same software.

**What we promise:** rebuilding a release tag gives **the same package set** as the
published image (every Python package at the same version, checked against the same
hashes). We don't promise a bit-for-bit identical image: file timestamps inside the layers
can differ between builds, so the image digest can differ even when the content is the same.
Compare package lists (SBOMs), not digests.

Everything the build uses is pinned:

| Input | Pinned in |
|---|---|
| Dockerfile frontend | `Dockerfile` line 1, by digest |
| Base image (Python 3.12, Debian slim) | `Dockerfile` `FROM` lines, by digest |
| Python packages (connector + Google Ads library) | `requirements.lock`: exact versions + sha256 of every file, installed with `pip --require-hashes` |
| Build backend (hatchling) | `requirements-build.lock`, same rules; used only to build the wheel, not shipped |
| tini (the container's init process) | `Dockerfile` `ADD --checksum=sha256:…` of the upstream release binary |
| Timestamps | `SOURCE_DATE_EPOCH` = the tagged commit's time |

## Option A: rebuild the image and compare its SBOM

Needs Docker (with buildx) and git. The image is `linux/amd64`.

```bash
git clone https://github.com/Obsidio-Labs/syncpulse-connector.git
cd syncpulse-connector
git checkout vX.Y.Z
docker buildx build --platform linux/amd64 \
  --build-arg SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)" \
  -t syncpulse-connector:vX.Y.Z-local --load .
```

Make an SBOM of your build with syft (any recent version) and compare its Python packages
with the published, signed SBOM (`sbom-syncpulse-connector.spdx.json` on the GitHub Release;
verify the release files first, see the release notes):

```bash
syft scan docker:syncpulse-connector:vX.Y.Z-local -o spdx-json=local.spdx.json
python scripts/check_sbom_lock.py local.spdx.json requirements.lock
python scripts/check_sbom_lock.py sbom-syncpulse-connector.spdx.json requirements.lock
```

Both must print `EQUAL`. The checker allows two extras besides the lock: `pip` (the copy
that comes with the base image) and the connector itself.

## Option B: install with pip, no Docker

Needs Python 3.12 on Linux (x86-64). Other platforms may need different wheels; the lock
lists every published file's hash, so pip refuses anything that doesn't match.

```bash
git checkout vX.Y.Z
python3.12 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-build.lock
pip install --require-hashes -r requirements.lock
pip install --no-deps --no-build-isolation .
python -m agent
```

The connector then starts in setup mode on `http://127.0.0.1:8181` (see SETUP.md). DRY RUN is
on by default: it reads your campaigns and logs what it would switch, and changes nothing.

## Running the tests

```bash
pip install --require-hashes -r requirements-build.lock
pip install --require-hashes -r requirements-dev.lock
pip install --no-deps --no-build-isolation .
python -m pytest
```

The suite runs under a network guard: any connection off loopback fails the run.

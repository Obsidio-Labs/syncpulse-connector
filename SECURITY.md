# Security policy

## Reporting a vulnerability

Please report security issues **privately**, not in a public issue:

- by e-mail to **security@obsidiolabs.com**, or
- through GitHub's private vulnerability reporting: **Security → Report a vulnerability** on
  this repository.

Please include what you found, the version (or image digest) affected, and the steps to
reproduce it. Don't include real credentials, feed keys or customer data; if a report needs a
sample, use made-up values.

We will acknowledge your report, keep you informed while we work on it, and credit you in the
release notes if you wish.

## Scope

- the SyncPulse Connector (this repository): the connector process, its local web page, the
  Google Cloud install scripts (`deploy/gcp/`) and the UI proxy (`deploy/ui-proxy/`);
- the release artefacts: signed images, SBOMs, provenance, release files.

Issues in Obsidio's feed service (`feed.obsidiolabs.com`) can be reported the same way.

## Supported versions

Security fixes go into the latest release. The install's `update.sh` moves an install to a new
release without losing data (see [SETUP.md](SETUP.md#3a-google-cloud-the-customer-install)).

How the connector is built to be safe, and how to check it, is described in
[docs/TRANSPARENCY.md](docs/TRANSPARENCY.md).

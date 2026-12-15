# Changelog

Every release of SyncPulse Connector, newest first. Versions follow `agent/__init__.py`;
each release is a signed tag `vX.Y.Z` with its images, SBOMs and checksums (see
[`BUILDING.md`](BUILDING.md) to rebuild one and compare).

## 0.1.1

- **Google Ads sign-in:** token refresh now uses Google's `oauth2.googleapis.com` endpoint,
  which the egress allowlist allows. Before, the Google Ads library refreshed at its own
  default (`accounts.google.com`), which the allowlist refused, so after a successful sign-in
  Check access and every Google Ads call failed with `PLATFORM_ERROR`. No setting changes;
  the allowlist and the Google Cloud firewall are unchanged.

## 0.1.0

First public release.

- **Switching.** Receives timed windows for your registered SyncPulse campaigns from the feed
  (`docs/protocol.md`) and, per your local mapping, switches the mapped campaigns (DV360:
  insertion orders) on for the window and back at its end; Google Ads, Meta, DV360 and TikTok
  connectors (what each has been proven to do live: the README's "Supported platforms").
  Restores work without the feed and across restarts.
- **DRY RUN by default.** Reads and decisions run for real; no change is made on any platform
  until the deployment is switched to live, together with Obsidio.
- **Local UI.** Setup checklist, credential sign-in (your own OAuth clients and apps), mapping
  pickers with a confirmation page, Live Monitor, a hash-chained activity log with export and
  integrity check, local reports with uplift and CSV export, go-live checks.
- **Metrics.** Daily metrics collected per mapped entity and stored encrypted; shared with
  Obsidio only per campaign, only the metrics you tick and confirm, withdrawable.
- **Network.** Egress limited in code to the feed host and the platform APIs (an allowlist,
  with a DNS backstop); on Google Cloud also by a firewall policy.
- **Google Cloud install.** One-command install, update (with host OS refresh), restore from a
  snapshot, mode change and uninstall from Cloud Shell; the UI behind Identity-Aware Proxy.
- **Supply chain.** Every build input pinned (base images by digest, Python packages by
  hash); images signed keylessly with an SBOM and build provenance.

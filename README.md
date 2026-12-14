# SyncPulse Connector

The software side of **SyncPulse Agency Edition**, by Obsidio Labs. A small, self-hosted
process that turns **TV airings into ad-platform switches**, on your side. Obsidio detects
your TV spots on air and sends timed **windows**; the connector, running in your own
infrastructure with your own credentials, switches the campaigns **you** mapped.

- **Obsidio decides when** (a window opens when a spot airs and has an end time).
- **You decide what** (per campaign and platform: which entities switch on, which pause).
- **Your credentials and your mapping never leave your machine.**

It makes outbound connections only: to the Obsidio feed and to your ad platforms' APIs.

**To install and set it up, read [`SETUP.md`](SETUP.md)**: a step-by-step guide for a
non-technical user, from the install in your own Google Cloud project (an "Open in Cloud
Shell" button, a short tutorial, signatures checked before anything is deployed) to the first
windows in DRY RUN. About $20–21 a month in Google Cloud charges.

**Reviewing it for your agency?** [`docs/TRANSPARENCY.md`](docs/TRANSPARENCY.md) says what the
connector can and can't do, what leaves your cloud, and how to check each point yourself.

---

## How it works

```
OBSIDIO                                      YOUR INFRASTRUCTURE
┌──────────────────────────┐                 ┌──────────────────────────────────┐
│ TV capture + detection   │                 │ SyncPulse Connector              │
│ SyncPulse campaigns      │  outbound WSS   │  • feed client (REST fallback)   │
│ feed.obsidiolabs.com     │ ◄────────────── │  • local mapping (yours)         │
│  • campaign catalogue    │ ──────────────► │  • window engine + local timer   │
│  • window_open / extend  │  windows, facts │  • platform connectors           │
│  • capture heartbeats    │                 │  • encrypted local store         │
└──────────────────────────┘                 └───────────────┬──────────────────┘
                                                             │ your credentials
                                                             ▼
                                              Google Ads · Meta · DV360 · TikTok
```

1. Obsidio registers your SyncPulse campaigns for you; the connector receives them as a
   read-only **catalogue** (names, channels, flight dates, ads).
2. In the connector's local UI you **map** each campaign, per platform: an auth slot, an
   account, the **triggered** entities (off normally, on during a window) and the
   **untriggered** ones (on normally, paused during a window). Every entity is checked on
   the platform before the mapping is saved, and nothing is switched until you confirm.
3. When a spot airs, the feed sends `window_open` with an absolute `ends_at` (and
   `window_extend` on a repeat airing). The connector saves the window **before acting**,
   enables the triggered entities, then pauses the untriggered ones on each platform once all
   of that platform's triggered enables succeeded.
4. At `ends_at` the connector **restores everything on its own**, with or without the feed
   connection and across restarts. There is no "stop" message, and feed silence never
   changes anything.

## What crosses the wire

- **Feed → connector:** the catalogue, windows (`window_id`, `campaign_ref`, `spot_ref`,
  channel, `detected_at`, `ends_at`), detection events (record only), capture-health
  heartbeats. Never platform ids, mappings, configuration, credentials or code: the
  connector drops anything else.
- **Connector → feed:** a heartbeat (version, uptime, feed lag), plus metrics only where the
  operator opted in (below). Nothing else.
- **Metric sharing** (`POST /v3/metrics`) is opt-in per campaign and per metric, default none.
  Only metrics that are ticked **and confirmed** on the "Confirm and start sharing" page are
  sent: daily counts and cost (+ currency), never rates, for the mapped days inside the
  flight, with the mapped campaigns' IDs and names. Un-ticking applies at once: the connector
  sends a withdrawal and the feed erases those values (all of them, names included, when
  everything is un-ticked), retried until delivered. Sharing is independent of DRY RUN.
- Every window is capped at a **local** maximum length (default 60 min; the Settings page can
  shorten it to 1–60 min), which the feed cannot change.

The contract is [`docs/protocol.md`](docs/protocol.md) (v3.1).

## Security model

- Platform credentials and the feed key live in an **encrypted local store** (Fernet; key
  derived from an auto-generated machine-local keyfile, no passphrase). In the UI, secrets
  are **write-only**: never shown again once saved.
- The mapping and every window live in a local SQLite database (`connector.db`, WAL,
  `synchronous=FULL`), so a crash never loses a decision that was acted on.
- The local UI binds to `127.0.0.1` and is protected by an admin password, CSRF tokens, a
  strict CSP and login throttling. On Google Cloud it is reached through a Cloud Run proxy
  with Identity-Aware Proxy in front of the password (see SETUP.md). The VM has no public
  address, and a firewall policy lets it reach only the feed and the ad-platform APIs.
- Every frame, platform call, decision and operator action goes to an append-only,
  hash-chained activity log (exportable, verifiable).
- **DRY RUN is on by default**: the connector reads the platforms and logs
  `DRY RUN: would …`, but makes no change. Going live is a configuration change made
  together with Obsidio during the pilot, after the DRY RUN review (SETUP.md §10); there is
  no switch in the UI.

## Supported platforms

| Platform | Switched entity | Tested |
|---|---|---|
| Meta | campaign | switching proven live on a real ad account (December 2026) |
| Google Ads | campaign | tested against simulated platforms; live check pending |
| DV360 | insertion order (draft insertion orders are refused) | tested against simulated platforms; live check pending |
| TikTok | campaign | tested against simulated platforms; live check pending |

## Running it

- **Agencies:** see **[`SETUP.md`](SETUP.md)**: the Google Cloud install, setup token, admin
  password, feed key, platform sign-ins, mapping, metric sharing, DRY RUN, activity log,
  troubleshooting.
- **Developers and testers:** [`docs/docker.md`](docs/docker.md) runs it with Docker on a
  computer (not the customer install).

## Developing

Requires Python 3.12+.

```bash
pip install -e ".[dev]"            # add ,connectors for the real Google Ads library
pytest                              # the suite; a network guard blocks anything off loopback
python -m agent                     # run from source; open http://127.0.0.1:8181
```

Copy `.env.example` to `.env` for local settings, but **never put the feed key in `.env`**:
paste it in the setup wizard (an env key silently overrides every UI paste).

| Variable | Default | Meaning |
|---|---|---|
| `OBSIDIO_FEED_URL` | `https://feed.obsidiolabs.com` | The feed. `http://127.0.0.1:<port>` for a local fake feed. |
| `OBSIDIO_DRY_RUN` | `true` | `false` makes real platform changes (go-live is done with Obsidio; never on your own). |
| `OBSIDIO_MAX_WINDOW_MINUTES` | `60` | Local cap on every window (the Settings page may only shorten it). |
| `OBSIDIO_STORE_DIR` | `config/store` | Encrypted store + `connector.db`. |
| `OBSIDIO_UI_PORT` / `OBSIDIO_UI_BIND` | `8181` / `127.0.0.1` | Local UI. |
| `OBSIDIO_FEED_API_KEY` | unset | Headless deployments only (`OBSIDIO_UI_ENABLED=false`). |

A local fake feed for manual runs: `python -m tests.fake_feed --port 8799` (prints its key),
then `OBSIDIO_FEED_URL=http://127.0.0.1:8799 python -m agent`.

## Where to look

| You want… | Read this |
|---|---|
| To install and run the connector | [`SETUP.md`](SETUP.md) |
| What it can and can't do, what leaves your cloud, how to check | [`docs/TRANSPARENCY.md`](docs/TRANSPARENCY.md) |
| The feed wire contract | [`docs/protocol.md`](docs/protocol.md) |
| To rebuild it from source and compare with the release | [`BUILDING.md`](BUILDING.md) |
| How the Google Cloud install scripts work | [`deploy/gcp/README.md`](deploy/gcp/README.md) |
| To report a security issue | [`SECURITY.md`](SECURITY.md) |
| Docker, for developers and testing | [`docs/docker.md`](docs/docker.md) |
| What changed in each release | [`CHANGELOG.md`](CHANGELOG.md) |

## License

Elastic License 2.0 (ELv2), © ARALIA GROUP SRL (Obsidio Labs). See [LICENSE](LICENSE).
Third-party software and its licences: [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

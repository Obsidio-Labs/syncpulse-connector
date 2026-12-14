# SyncPulse Detection Feed Protocol v3.1 (public edition)

This is the wire contract between the Obsidio feed (`feed.obsidiolabs.com`) and the
SyncPulse Connector. It is published so that you can check exactly what the feed can send to
your connector and what your connector sends back.

- **The wire content is unchanged from Obsidio's maintained copy.** Every frame, field, close
  code, limit and validation rule below is the same, and a test in this repository
  (`tests/test_protocol_public.py`) keeps the two copies equal.
- What this edition leaves out: how Obsidio operates its own side (its databases, detection
  pipeline internals and administration). The feed-side rules that decide *which* detections
  produce frames and *how* windows are computed are summarised in §5.5 and §5.6.
- In this document, **the agent** means the connector, and **the operator** means the person
  who runs the connector for the agency.
- **Version 3.1.** A change to the wire needs a new version number (§9).

## 1. Purpose and principles

The feed connects Obsidio to a SyncPulse Connector. Feed → agent it carries **facts** and
**timed windows**; agent → feed it carries a heartbeat and, only with local per-campaign
consent, metrics.

- **Unit = SyncPulse campaign.** Obsidio registers the agency's SyncPulse campaigns for the
  feed. A campaign has many ads (own spots and competitor spots); every ad under a registered
  campaign is in scope, including ads added later.
- **Feed → agent:**
  - *Facts:* the campaign catalogue (§5.1), detection events (§5.2), capture health (§6).
  - *Timed windows:* `window_open` / `window_extend` on a `campaign_ref`, with an absolute
    `ends_at`. Windows are computed **Obsidio-side** from detections plus the SyncPulse
    campaign's configuration (activation duration, extend on repeat, dayparts, channels).
- **What the feed can and cannot do.** The feed may only open and extend **timed windows on
  campaign_refs**. It can never carry platform identifiers, mappings, configuration,
  credentials, code, or data requests (§10). There is no "stop" message: every window ends at
  its own `ends_at`, restored **locally** by the agent, which also clamps every window to a
  **local maximum length** (§8.1).
- **The agent decides:** which platform entities a campaign controls (local mapping only),
  how they are switched (§8.3), retries and reconciliation, the local restore at `ends_at`,
  local reporting, and whether to share metrics.
- **Obsidio learns:**
  - which agency connected, the agent heartbeat (§7.2) and the replay cursor (a feed-issued
    `event_id`);
  - **only for campaigns the operator opted in** (§4.3): the mapped entities' platform, id,
    name and role, and the ticked daily metrics (cost and currency only if ticked).
  - Obsidio already holds the agency's advertiser, campaign and ad names, because the agency
    is a SyncPulse customer.
- **Obsidio never learns:** credentials, platform accounts, the mapping of campaigns that are
  not opted in, or any metrics or cost unless the operator opts in per campaign.
- **Source and storage (Obsidio side).** Detections and campaign configuration are read
  read-only from SyncPulse. Capture health comes from detector and recording metadata, never
  from detections (§6). Registrations, windows, the event sequence and consented metrics live
  in the feed service's own database, separate from SyncPulse's.
- **Google Ad Manager is out of scope.**

## 2. Transport

Paths use a `/v3/` prefix.

| Channel | Endpoint | Use |
|---|---|---|
| WebSocket (live) | `wss://feed.obsidiolabs.com/v3/stream` | Primary: catalogue, events, windows, heartbeats |
| REST (replay) | `GET https://feed.obsidiolabs.com/v3/events?since=<event_id>&limit=<n>` | Gap fill, catch-up after downtime, fallback when WS is unavailable |
| REST (catalogue) | `GET https://feed.obsidiolabs.com/v3/catalogue` | Current catalogue; REST-only clients and UI refresh |
| REST (heartbeat) | `POST https://feed.obsidiolabs.com/v3/agent-heartbeat` | Agent heartbeat when running REST-only |
| REST (metrics) | `POST https://feed.obsidiolabs.com/v3/metrics` | Consented metrics intake. Used **only** when local consent exists for that campaign, plus the withdrawal call when consent is reduced (§4.3) |
| REST (health) | `GET https://feed.obsidiolabs.com/v3/health` | Unauthenticated liveness for Obsidio's external uptime monitor. Agents don't need it |

- TLS terminates at Cloudflare in front of the feed.
- The client sends `Obsidio-Feed-Protocol: <MAJOR.MINOR>` (`3.1`; a v3.0 client sends `3.0`)
  on every request and on the WS handshake. Any `3.x` is accepted. `/v3/health` needs no
  header.
- An unsupported **major** version gets WS close `4426` or HTTP `426`.

## 3. Authentication and tenancy

- **One API key per agency** (a feed "tenant"), format `obs_feed_<43 url-safe chars>`
  (`secrets.token_urlsafe(32)`).
- The key is sent as `Authorization: Bearer obs_feed_…` on the WS handshake and on every REST
  call. It is **never put in a query string**.
- **Hashed at rest.** The feed stores `SHA-256(key)` (hex) plus a short non-secret key id for
  display. Lookup is by hash. The plaintext is shown once at issuance and never stored or
  logged.
- **Rotation.** At most two active keys per tenant, so rotation needs no downtime. Revocation
  closes live sockets on that key with `4403`.
- **Tenant.** A tenant is bound to one SyncPulse agency record. The tenant id is never sent
  to the agent.
- **WS handshake.** The server accepts, validates the key, and closes `4401` before sending
  any data if the key is invalid.

## 4. Messages

All frames are JSON objects with a `type`.

- Timestamps are UTC ISO-8601 with `Z` and millisecond precision, e.g. `2026-11-15T14:03:27.512Z`.
- **Naive or offset-only timestamps are a protocol violation.**
- **Replayable frames.** `event`, `window_open` and `window_extend` each carry an `event_id`
  from **one per-tenant sequence**, so one cursor covers all three (§7.1). The catalogue and
  heartbeats are snapshots and carry no `event_id`.

### 4.1 Feed → agent

**`hello`**: the first frame after successful auth.
```json
{"type":"hello","protocol_version":"3.1","server_time":"…Z",
 "last_event_id":10452,"oldest_event_id":9810,
 "heartbeat_interval_s":30,"replay_retention_days":7}
```

**`catalogue`**: the tenant's full registered-campaign list (schema in §5.1). Sent once after
`subscribe`, **before** any replayed or live frame, and again whenever it changes.

**`event`**: one detection fact, record-only (schema in §5.2).

**`window_open`** / **`window_extend`**: timed windows (schema in §5.3).

**`heartbeat`**: every `heartbeat_interval_s` (30 s). Capture health only, for the tenant's
own channels (schema in §6).
```json
{"type":"heartbeat","server_time":"…Z","last_event_id":10452,
 "detector":{"status":"ok","last_cycle_age_s":4},
 "channels":[{"channel":"Pro TV","capture":"ok","recording_age_s":1,"segment_age_s":3},
             {"channel":"Antena 1","capture":"missing","recording_age_s":null,"segment_age_s":null}]}
```

**`replay_truncated`**: sent when the requested `since` is older than retention.
```json
{"type":"replay_truncated","requested_since":120,"oldest_event_id":9810}
```
- It is sent after the `catalogue` and before the first replayed frame.
- It is sent only for `since` > 0 that lies below the pruned watermark. **`since` = 0 is a
  first sync and never produces `replay_truncated`**, on WS as on REST (§4.3). `since` =
  `null` (live only) never does either.

**`error`**: always followed by a close.
```json
{"type":"error","code":"KEY_REVOKED","message":"…"}
```

Connection order: `hello` → (client `subscribe`) → `catalogue` → `replay_truncated` (only if
§4.1 applies) → replayed frames with `event_id > since` → live frames and heartbeats.

If the catalogue cannot be built yet (for example right after a feed start), the feed sends
nothing after `hello` until it can. The client-heartbeat deadline (§7.2) still applies, so a
client that keeps sending `agent_heartbeat` keeps the socket open. The catalogue always
precedes every replayed frame.

### 4.2 Agent → feed (WebSocket)

**`subscribe`**: must be the first client frame, and is sent once per connection.
```json
{"type":"subscribe","since":10440}
```
- `since` is the highest `event_id` the agent has durably processed, or `null` for "live
  only, no backlog".
- The server streams replayable frames with `event_id > since` in ascending order, then
  continues live.
- `since` is a feed-issued id and carries no agency information.

**`agent_heartbeat`**: every 60 s.
```json
{"type":"agent_heartbeat","agent_version":"2.0.0","uptime_s":86400,"feed_lag_s":1.4}
```

**Nothing else on the WebSocket.**
- There are no acks, no status, no campaign, account or mapping data on the WS.
- Any other client frame, or any extra field in these two, is a protocol error and gets close
  `4400`.

**The complete agent→feed data inventory:**
- the API key, the protocol header, the `since` cursor and the three heartbeat fields —
  always;
- **only for campaigns the local operator opted in**, via `POST /v3/metrics` (§4.3): the
  consent manifest and the daily rows it allows, plus a row-less withdrawal call when the
  operator un-ticks metrics. The agent never calls that endpoint for a campaign that has never
  been opted in.

### 4.3 REST

**`GET /v3/events?since=<event_id>&limit=<1..1000, default 500>`** returns 200:
```json
{"protocol_version":"3.1","server_time":"…Z","events":[ … ],
 "next_since":10452,"has_more":false,"oldest_event_id":9810,
 "heartbeat":{ …same body as the WS heartbeat, minus "type"… }}
```
`events` holds the replayable frames (`event`, `window_open`, `window_extend`) exactly as on
the WS, each with its `type`.

**Truncation (REST).** REST has no `replay_truncated` frame. The rule is:
- **`since` > 0 and `since` < `oldest_event_id` means the replay was truncated**: frames after
  `since` may have aged out of retention, and the page resumes at `oldest_event_id`. The agent
  shows the gap as in §7.1.
- `since` ≥ `oldest_event_id` means nothing after `since` was lost.
- `since` = 0 is a first sync, not a gap.
- `oldest_event_id` is `null` while the tenant has no retained frames.
- The rule never misses a truncation. Because `event_id`s are gapped (§5.2), it can also
  report one when nothing was lost. WS `replay_truncated` is exact.

**`GET /v3/catalogue`** returns 200 with the `catalogue` frame body (§5.1) minus `type`. It
returns **`503`** with error code `UNAVAILABLE` while the catalogue cannot be built. Retry
later; nothing else about the tenant has changed.

**`GET /v3/health`**. Unauthenticated. It returns no tenant, channel or event data and is not
rate limited: `200` `{"status":"ok","protocol_version":"3.1"}` while the feed's detection
reads are current, otherwise `503` `{"status":"degraded"}`.

**`POST /v3/agent-heartbeat`** with body `{"agent_version":…,"uptime_s":…,"feed_lag_s":…}`
returns `204`. Any other field returns `400`.

**`POST /v3/metrics`**. One request per `campaign_ref`; returns `204`.
```json
{"consent":{"campaign_ref":"5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30",
            "metrics":["impressions","clicks","cost"],
            "granted_at":"2026-11-15T09:12:00.000Z"},
 "rows":[{"platform":"google_ads","entity_id":"1234567890",
          "entity_name":"Brand X — Search","role":"triggered",
          "date":"2026-11-14","timezone":"Europe/Bucharest",
          "impressions":10432,"clicks":211,"cost":"184.20","currency":"RON"}]}
```
- `consent` is the **consent manifest**: the campaign and exactly the metrics the operator has
  ticked now. It is authoritative on every request. `granted_at` is when the current tick set
  was saved locally.
- **Metric names** are listed per platform in the whitelist below, `cost` included.
- Each row has:
  - `platform` (`google_ads` | `meta` | `dv360` | `tiktok`);
  - `entity_id` (the mapped entity: a campaign, or a DV360 insertion order), `entity_name`,
    `role` (`triggered` | `untriggered`);
  - `date`: one reporting day, `YYYY-MM-DD`, **in the platform account's time zone**;
  - `timezone`: the IANA name of that account time zone, sent on every row;
  - the ticked metrics;
  - `currency` (ISO 4217) **iff** `cost` is ticked. `cost` is a **decimal string in major
    currency units** (e.g. `"184.20"`): not micros, not a JSON float.
- **The feed validates and rejects with `400`** a row with any key outside the row fields plus
  the manifest's metrics; `currency` without `cost` or `cost` without `currency`; or a
  non-empty `rows` with an empty `metrics` list. It rejects with `403` a `campaign_ref` not
  registered to the calling tenant.
- Rows upsert on `(campaign_ref, platform, entity_id, date)`, so re-sends and backfills are
  idempotent.
- **Withdrawal (un-ticking).** When the operator un-ticks one or more metrics of a campaign,
  the agent stops sending them and immediately sends a request for that campaign with the
  reduced manifest (an empty `metrics` list when nothing is left) and `rows: []`, retrying
  until it is delivered. On receipt the feed **deletes the stored values of every metric not
  in the manifest, for that campaign**, across its whole shared history. Rows left with no
  metric are deleted entirely, including entity id and name. This withdrawal call is the only
  use of the endpoint without current consent.
- Stored in the feed service's own database only, never in SyncPulse's main database.

#### Metrics whitelist and validation

**The list is per platform**: a row may carry only metrics that are in the manifest **and** in
its own platform's list.

| `platform` | Metrics |
|---|---|
| `google_ads` | `impressions`, `clicks`, `ctr`, `engagements`, `interaction_rate`, `video_trueview_views`, `video_quartile_p25_rate`, `video_quartile_p50_rate`, `video_quartile_p75_rate`, `video_quartile_p100_rate`, `view_through_conversions`, `conversions`, `all_conversions`, `cost` |
| `meta` | `impressions`, `clicks`, `inline_link_clicks`, `ctr`, `reach`, `frequency`, `video_thruplay_watched_actions`, `video_p25_watched_actions`, `video_p50_watched_actions`, `video_p75_watched_actions`, `video_p100_watched_actions`, `post_engagement`, `actions`, `cost` |
| `tiktok` | `impressions`, `clicks`, `ctr`, `reach`, `frequency`, `video_play_actions`, `video_watched_2s`, `video_watched_6s`, `video_views_p25`, `video_views_p50`, `video_views_p75`, `video_views_p100`, `engagements`, `cost` |
| `dv360` | `impressions`, `clicks`, `ctr`, `active_view_viewable_impressions`, `video_views`, `complete_views_video`, `engagements`, `cost` |

`consent.metrics` may list any name in the union of the four lists. A name outside the union
is a `400`.

- **What the connector sends.** Counts and `cost` (with `currency`) only. It sends no rate: no
  `ctr`, `interaction_rate`, `video_quartile_p*_rate` or `frequency`, because every normal
  rate can be rebuilt from the counts. These names stay in the whitelist, and the feed still
  accepts them.
- **Meta video metrics** (`video_thruplay_watched_actions`,
  `video_p25/p50/p75/p100_watched_actions`) are sent as the **integer count** of their
  `video_view` action, never as Meta's action list.

**Value types**
- **Rates and fractional values** are non-negative finite JSON numbers: `ctr`, `interaction_rate`, `video_quartile_p*_rate`, `frequency`, `conversions`, `all_conversions`. Google attributes conversions fractionally.
- **`cost`** is a decimal string in major units: `^\d{1,15}(\.\d{1,6})?$`, e.g. `"184.20"`. Not micros, not a number.
- **`actions`** (Meta) is a list of `{"action_type", "value"}` objects. `action_type` must be one of these non-monetary types: `link_click`, `post_engagement`, `page_engagement`, `post_reaction`, `comment`, `post`, `like`, `video_view`, `landing_page_view`, `post_save`, `onsite_conversion.post_save`, `photo_view`, `rsvp`. Each type appears at most once. `value` is a non-negative number **or a numeric string** (Meta's native form, e.g. `"12"`).
- **All other metrics are counts**: non-negative JSON integers. Booleans and floats are rejected.
- Every number is at most 2^53.

**Row fields**
- `platform`: one of the four above.
- `entity_id`: a string of 1–64 characters, `[A-Za-z0-9][A-Za-z0-9_.:-]*`.
- `entity_name`: 1–512 characters, no control characters.
- `role`: `triggered` | `untriggered`.
- `date`: a real calendar day, `YYYY-MM-DD`. It may be at most one day after the feed's current UTC date (the account day can lead UTC).
- `timezone`: an IANA zone name.
- `currency`: `^[A-Z]{3}$` (ISO 4217 alphabetic), present **iff** the row carries `cost`.

A row must carry at least one metric. A metric a row leaves out keeps its stored value; the
next manifest decides whether it stays.

**Also rejected with `400`** (the whole request; nothing is written, and no withdrawal is
applied):
- two rows with the same `(platform, entity_id, date)`;
- duplicate JSON keys, or `NaN` / `Infinity`;
- a manifest listing a metric twice;
- `granted_at` more than 5 minutes ahead of the feed clock;
- **`STALE_CONSENT`**: a manifest whose `granted_at` is older than the stored manifest's and
  that would add a metric to it. A delayed retry must not undo a withdrawal. An older manifest
  that only removes metrics is accepted, because withdrawing is always safe; the stored
  `granted_at` stays the newer one;
- **`TOO_LARGE`**: a body over the size cap (below).

**The manifest applies on every request**, not only on row-less calls: values of metrics
outside it are deleted for that campaign, as in a withdrawal, before the rows are upserted.

**Ownership and flight (`403`)**
- A `campaign_ref` that is unknown, or registered to another tenant, gets the same `403` (no
  existence oracle).
- For the tenant's own **inactive** registration (e.g. after flight end), a **withdrawal**
  (`rows: []`, any reduced manifest) is **always accepted (`204`), forever**.
- **For every registration, active or inactive**, rows are accepted only if **every** row's
  `date` is inside the campaign's flight (`start_date` .. `end_date`, inclusive). An unset
  bound is open. One row outside means a `403` for the whole request, and nothing is written.
- If the campaign no longer exists, rows get `403`; a withdrawal is still accepted.
- If the flight cannot be read, the request gets `503 UNAVAILABLE` and nothing is written.
  Retry later. A withdrawal never needs that read.

**Sending cadence and limits**
- Agents send metrics **every 6 hours**. Each send upserts the current day's partial totals and may restate the previous 7 days (late-settling platforms). Re-sends are idempotent.
- Per tenant, a token bucket of **120 requests**, refilled at **240 per hour** (one per 15 s). When it is empty the feed answers `429` with `Retry-After` (seconds). This fits 4 scheduled sends a day for 100 campaigns, plus retries and withdrawals. Metrics requests do not count against the other REST routes' limit.
- At most **1000 rows** per request (`400` above it) and a body of at most **2 MiB** (`400 TOO_LARGE`). Larger backfills are split into several requests.
- These are the feed's defaults. A client must handle `429` and `400` by waiting or splitting, never by dropping a withdrawal: the withdrawal call is retried until it is delivered.

**Error body** *(all REST errors)*: `{"error":"<CODE>","message":"<text>"}`. The codes are `BAD_REQUEST`, `TOO_LARGE`, `STALE_CONSENT`, `UNAUTHORIZED`, `KEY_REVOKED`, `TENANT_DISABLED`, `FORBIDDEN`, `UNSUPPORTED_PROTOCOL`, `RATE_LIMITED` and `UNAVAILABLE`. Messages name fields, metric names and row indexes; they never echo metric values, entity ids or entity names.

Errors:

| HTTP status | Meaning |
|---|---|
| `400` | Malformed body or a field outside the spec / manifest; `STALE_CONSENT`; `TOO_LARGE` |
| `401` | Bad key |
| `403` | Revoked key, disabled tenant, `campaign_ref` not owned by the tenant, or rows dated outside the flight |
| `426` | Version mismatch |
| `429` | Rate limited, with `Retry-After` |
| `503` | `UNAVAILABLE`: the catalogue (`GET /v3/catalogue`) or a campaign's flight (`POST /v3/metrics` with rows) cannot be read right now; retry |

### 4.4 Close codes (WS)

| Code | Meaning | Agent behaviour |
|---|---|---|
| 1000/1001 | Normal close / server restarting | Reconnect with backoff |
| 4400 | Malformed or unexpected client frame | Log; reconnect with backoff (this is a bug) |
| 4401 | Unknown key | Fatal until the operator re-enters the key |
| 4403 | Key revoked / tenant disabled | Fatal until reconfigured |
| 4408 | Client heartbeat missing | Reconnect |
| 4409 | Superseded by a newer connection on the same key | Reconnect with backoff; surface "another agent is using this key" if repeated |
| 4426 | Unsupported protocol major | Fatal; "update required" |
| 4429 | Rate limited | Reconnect after backoff ≥ 60 s |

The feed **must** implement every code listed. No close code changes platform state (§10).

## 5. Schemas

Identifiers `campaign_ref`, `spot_ref` and `window_id` are UUID v4 in lowercase canonical form:
opaque, random, not derived from any internal id or name.

### 5.1 Catalogue

```json
{"type":"catalogue","catalogue_version":17,"generated_at":"…Z",
 "campaigns":[
   {"campaign_ref":"5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30",
    "campaign_name":"Brand X Winter 2026","advertiser_name":"Brand X",
    "channels":["Antena 1","Pro TV"],
    "flight_start":"2026-11-20","flight_end":"2026-12-24",
    "ads":[{"spot_ref":"0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59","ad_name":"brandx_winter_30s"},
           {"spot_ref":"7e2a9c41-3d5b-4f0e-8a1c-6b9d2e4f7a13","ad_name":"competitor_y_20s"}]}]}
```

| Field | Definition |
|---|---|
| `catalogue_version` | Increments on every change, per tenant |
| `campaign_ref` | Per registered campaign; stable for the life of the registration |
| `campaign_name`, `advertiser_name` | The real SyncPulse names |
| `channels` | Names of the campaign's active attached channels, ordered by name |
| `flight_start`, `flight_end` | The campaign flight as calendar dates, `YYYY-MM-DD`, Europe/Bucharest |
| `ads[].spot_ref` | Per ad; assigned by the feed the first time it sees the ad under a registered campaign, stable while the registration lasts. A new ad is normally listed before its first frame |
| `ads[].ad_name` | The ad name |

- **Facts only.** The catalogue lists only the tenant's own active registrations. It carries
  no window configuration, no platform data and no instruction.
- Always a **full snapshot**; the agent replaces its stored copy.
- The feed re-sends it when a registration is added or removed, or any listed field changes
  (including an ad added to a registered campaign).

### 5.2 Event (detection fact, record-only)

```json
{"type":"event","event_id":10452,
 "campaign_ref":"5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30",
 "spot_ref":"0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59",
 "channel":"Pro TV","detected_at":"2026-11-15T14:03:27.512Z"}
```

| Field | Type | Definition |
|---|---|---|
| `event_id` | int64 > 0 | Feed-assigned. **Strictly increasing per tenant** across all replayable frames; gaps permitted; never reused |
| `campaign_ref` | UUID | The registered campaign of the detected ad |
| `spot_ref` | UUID | The detected ad (§5.1) |
| `channel` | string | The channel display name. Public information |
| `detected_at` | UTC `Z` | When Obsidio's detector **saved** the match (§5.4) |

- An `event` is **recorded for reporting only**. It never opens, extends or closes anything on
  the agent (§8.7).
- **`aired_at` is reserved** for a future minor version.
- Deliberately **excluded**: match confidence and duration, internal detection ids.
- One event corresponds to one saved detection that passes §5.5. Detection does not guarantee
  one event per airing: a second ad of the same campaign on the same channel shortly after
  the first may produce no event, SD/HD simulcasts are separate channels, and a restart on
  Obsidio's side can save one airing twice. The agent must be robust to near-duplicates.

### 5.3 Windows

```json
{"type":"window_open","event_id":10453,
 "window_id":"c3a1e6f2-8b4d-4e7a-9c2f-1d5b8a6e3f07",
 "campaign_ref":"5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30",
 "spot_ref":"0b6f1c2e-6a8f-4d5e-9b0a-3c7e2f1d4a59",
 "channel":"Pro TV","detected_at":"2026-11-15T14:03:27.512Z",
 "ends_at":"2026-11-15T14:13:27.512Z"}
```
```json
{"type":"window_extend","event_id":10461,
 "window_id":"c3a1e6f2-8b4d-4e7a-9c2f-1d5b8a6e3f07",
 "campaign_ref":"5d0c2a7e-1b3f-4c8e-9a6d-2f4b7e1c9a30",
 "spot_ref":"7e2a9c41-3d5b-4f0e-8a1c-6b9d2e4f7a13",
 "channel":"Antena 1","detected_at":"2026-11-15T14:09:02.004Z",
 "ends_at":"2026-11-15T14:19:02.004Z"}
```

Both frames carry the **same field set**, so a `window_extend` is self-contained (§8.1).

| Field | Definition |
|---|---|
| `window_id` | Per window; issued by the feed at open, repeated on every extend |
| `campaign_ref` | The registered campaign the window is on |
| `spot_ref`, `channel`, `detected_at` | On `window_open`, the detection that opened the window; on `window_extend`, the detection that extended it |
| `ends_at` | Absolute UTC end. On `window_extend`, the new end; it is always **later** than the previous `ends_at` of that window (§5.6) |

- `window_open` and `window_extend` are the **only** frames that can lead to a platform
  change, and only through the agent's local mapping (§8).

### 5.4 `detected_at`: precision

- `detected_at` is the save time of the match, **not** the start of the airing. It is
  converted from Europe/Bucharest wall-clock time to UTC at the feed, with daylight-saving
  changes resolved.
- The detector matches the last 45 s of each recording every cycle. A spot is therefore
  typically detected **up to ~45 s after it starts**, plus the detector cycle time, and can be
  later on some audio formats.
- Consumers must treat `detected_at` as "the spot was on air at or shortly before this
  instant". Windows are anchored on it (§5.6), so they start late by the same amount.

### 5.5 Event selection (feed side)

A detection produces one `event` (and is then fed to the window rule, §5.6) only if all of
these hold:
1. **Its campaign is registered** for the tenant, and the registration is active. Every ad of
   that campaign qualifies, including ads added after registration.
2. **Its ownership is consistent**: the campaign belongs to the tenant's agency. On a mismatch
   the feed emits nothing.
3. **It is a real detection**: simulated and test detections are excluded.
4. **It is not filler**: known non-airing detections are excluded.
5. **It has not been processed before** (no duplicates from the feed's own re-reads).
6. **It was saved at or after its registration's current activation time.** Re-registering a
   campaign moves that time forward. Consequence on the wire: every `event`, `window_open`
   and `window_extend` has `detected_at` ≥ the activation time of its registration at the
   time it was emitted.

The feed polls for new detections every second; the target detection → frame latency is under
2 s.

### 5.6 Window computation (feed side)

Inputs per selected detection `d` of campaign `C` at `t = detected_at` (UTC), read from the
SyncPulse campaign at processing time:
- `D` = the campaign's activation duration (default 10 minutes when unset);
- whether the campaign extends on a repeat airing, and its dayparts (Europe/Bucharest
  wall-clock).

Rule (campaign scope; the channel does not matter):
1. `until = t + D`.
2. **Daypart.** If dayparts are set and `t` is outside all of them, open nothing. If inside
   one, `until = min(until, end of that daypart window)`.
3. **If a window `W` of `C` is open at `t`** (`W.ends_at > t`):
   - with extend on repeat: if `until > W.ends_at`, set `W.ends_at = until` and emit
     `window_extend`; otherwise emit nothing. **An extend never shortens a window;**
   - without extend on repeat: emit nothing.
4. **Else** open `W` with a new `window_id`, `ends_at = until`, and emit `window_open`.

- "Open" is evaluated at `t`, not at wall-clock now, so late polls and restarts compute the
  same windows.
- The feed persists every window before emitting it, and restores open windows on restart.
- Windows are computed whether or not an agent is connected; delivery is through the replay
  sequence (§7).

## 6. Capture-health heartbeat (feed → agent)

Derived **only** from capture and detector metadata, never from detections:

| Field | Meaning | Rule |
|---|---|---|
| `detector.status` | How recently the detector completed a cycle | `ok` if ≤ 120 s ago; `stale` if older; `unknown` if not known |
| `detector.last_cycle_age_s` | Seconds since the last completed cycle | Seconds, or `null` if unknown |
| `channels[].channel` | Every active channel attached to one of **this tenant's registered, active campaigns**, deduped, ordered by name | Same names as `event.channel`. `[]` when the tenant has no active registrations |
| `channels[].capture` | Whether the channel's recording is being written | `ok` if written ≤ 60 s ago; `stale` if older; `missing` if there is no recording |
| `channels[].recording_age_s` | Seconds since the recording was last written | Seconds, or `null` |
| `channels[].segment_age_s` | Seconds since the detector last scanned that channel | Seconds, or `null`. A large value with `capture: ok` means the detector is not scanning that channel |

**Rules**
- **Tenant scoping.** A tenant's heartbeat never lists a channel used only by another tenant's
  campaigns. The `detector` block is always sent.
- The feed never opens or reads audio content; it reads file metadata only.
- **The heartbeat is display-only.** The agent must never change platform state because of
  heartbeat content (§10).

## 7. Delivery

### 7.1 Semantics

- **At-least-once** for replayable frames. The client dedupes by `event_id`: a durable high-water mark plus the ids processed in the last 24 h. A `window_open` for a `window_id` already held is a no-op.
- **Ordered.** Ascending `event_id` per connection and per REST page. For one detection the feed emits `event` before the `window_open` / `window_extend` it caused.
- **Cursor durability.** The agent persists its high-water mark **after** it has durably recorded the frame and, for a window, its persisted `ends_at` (§8.1). A crash can cause redelivery, never loss.
- **Replay retention: 7 days.**
  - Older cursors get `replay_truncated` and resume from `oldest_event_id` (REST: the §4.3 truncation rule). `since` = 0 is a first sync and is never truncated.
  - The agent shows the gap in its UI as a reporting-completeness warning.
  - A replayed window whose `ends_at` has passed is refused (§8.1); one still running is honoured for its remaining time.
- **Reconnect.** Delay is `min(60 s, 1 s × 2^attempt) + random(0, 1 s)`. Each connection sends `subscribe{since}` with the persisted cursor.
- **REST fallback.** After 2 failed WS connects, the agent also polls `GET /v3/events` every 30 s and `GET /v3/catalogue` on each poll cycle, until WS is restored. Both paths feed the same dedupe.

### 7.2 Heartbeat timing

| Direction | Interval | Contents | Liveness |
|---|---|---|---|
| Feed → agent `heartbeat` | 30 s | §6 | Agent: no frame for 90 s means the link is dead; reconnect. **No heartbeat (WS frame or REST `heartbeat` body) for 5 min raises a UI alert** (§8.5) |
| Agent → feed `agent_heartbeat` | 60 s | `agent_version` (string), `uptime_s` (int), `feed_lag_s` (number or null) | Feed: none for 150 s closes `4408` |

- `feed_lag_s` is the agent's receipt time minus `detected_at` for the most recent `event` received on this connection, or `null` if there has been none.
- The agent compares `server_time` with its own clock and warns in the UI if the skew exceeds 30 s. Because `ends_at` is absolute, skew shortens or lengthens windows by the same amount.

## 8. Agent behaviour (normative)

### 8.1 Window intake

**Local maximum window length.** The agent has a maximum window length, **default 60 min**, configurable **only locally** (never by the feed). For every `window_open` and `window_extend`, if `ends_at − detected_at` (the frame's own detection) exceeds it, the agent sets `ends_at = detected_at + max` and logs a WARNING. All rules below apply to the clamped `ends_at`. Each step is bounded by a real detection, so a run of repeat airings can still extend a window beyond the maximum, but the feed cannot set an end far from any detection.

On `window_open`:
1. Validate (§10 item 9) and clamp. **If `ends_at <= now` on receipt, refuse:** log and record for reporting only; nothing is opened.
2. If the `campaign_ref` has no local mapping, record only.
3. Otherwise **persist the window durably before any platform call**: `window_id`, `campaign_ref`, `spot_ref`, `channel`, `detected_at`, `ends_at`, and the entity set it will act on (taken from the local mapping at this moment). Then act (§8.3).

On `window_extend` (validated and clamped first):
- Known, still-open `window_id` with a later `ends_at`: persist the new `ends_at`; no platform call is needed beyond reconciliation.
- An `ends_at` not later than the stored one: ignore and log (an extend never shortens a window).
- Unknown `window_id`, or a known window that has already ended locally, with `ends_at > now`: **treated as a `window_open`** with the frame's fields (steps 2–3 above). With `ends_at <= now`: refused and logged.

### 8.2 Local restore guarantee

- The restore to baseline at `ends_at` is driven by a local timer that is **independent of the feed connection**, runs at startup before connecting, and survives restarts.
- It is rebuilt from the persisted window record alone.
- **There is no "stop" message the agent depends on.** Silence never changes platform state.

### 8.3 Activation semantics

The local mapping gives, per campaign and per platform, a list of **triggered** and a list of **untriggered** entities.
- **On open, per platform:** enable that platform's triggered entities. Pause that platform's untriggered entities **only if all of that platform's triggered enables succeeded**.
  - Otherwise leave the untriggered entities running, retry the failed enables with backoff while the window is open, and pause them once every triggered enable on that platform has succeeded.
  - Platforms are independent: a failure on one never holds back another.
  - A platform with untriggered entities and no triggered ones has nothing to wait for, so it pauses them on open.
- **At `ends_at`:** pause the triggered entities and re-enable the untriggered ones, regardless of the triggered pause result.
- Several windows open on one campaign: the campaign is windowed while any of them is open; the restore happens when the last one ends.

Also:
- **Failed calls are retried with backoff.**
- The agent **reconciles against the actual platform state** (read, then act idempotently) instead of recording a failure and moving on.
- An untriggered pause is preceded by the persisted restore record (§8.1).

### 8.4 Agent restart

On startup, before connecting to the feed, the agent:
1. Restores baseline for every window whose `ends_at` has passed.
2. Re-asserts **baseline** on every mapped entity: triggered paused, untriggered enabled. The one exception is entities of a still-open window, which are re-asserted to their windowed state.

### 8.5 Feed silence

- Silence never changes platform state. Open windows keep closing at their local `ends_at`.
- A **UI alert** is raised after 5 min without a feed heartbeat and cleared on the next one.
- Fatal close codes (4401/4403/4426) raise a persistent UI alert and stop reconnecting until the operator acts.

### 8.6 Catalogue

- The agent stores the latest catalogue and uses it for display and for the local mapping UI. It never changes platform state because of catalogue content.
- A `campaign_ref` that disappears from the catalogue keeps its local mapping, flagged "no longer registered". Its open windows still end at `ends_at`; no new windows will arrive.
- Channel and daypart filtering is **not** done by the agent: the campaign's channels and dayparts are applied Obsidio-side (§5.6).

### 8.7 Detection events

`event` frames are recorded for reporting (detections overlay, uplift). They never open, extend or close a window.

### 8.8 Metrics sharing

- Default: no metrics are shared.
- Per campaign, the operator ticks individual metrics (cost included). The UI shows next to the checkboxes: **"Sharing metrics also shares the IDs and names of the mapped campaigns."**
- When anything is ticked, the agent sends daily rows **only** for that campaign's mapped entities and **only** the ticked metrics (§4.3). Local reporting, including cost, works regardless of sharing.
- Un-ticking stops sending that metric and triggers the withdrawal call (§4.3), which deletes that metric's shared history for that campaign on the feed.

### 8.9 DRY_RUN

DRY_RUN is on by default: the agent reads the platforms and decides, but makes no change.
Turning it off is a local configuration change; the feed cannot change it (§10 item 3).

## 9. Versioning

- `protocol_version` is `MAJOR.MINOR`; the current version is `"3.1"`. It is carried in `hello`, REST bodies, `/v3/health` and the `Obsidio-Feed-Protocol` header. The feed accepts any `3.x` header and always reports its own version.
- **Minor** bumps are additive only: new optional fields (e.g. the reserved `aired_at`), new heartbeat keys, new close codes that degrade to "reconnect with backoff".
  - The agent parses feed→agent frames with an explicit allowlist. Unknown fields are **discarded before processing** and never stored or acted on.
  - Unknown message types are dropped and logged.
  - The feed, in contrast, rejects unknown agent→feed fields (§4.2, §4.3).
- **Major** bumps (removing or renaming a field, changing semantics) require a coordinated agent release. The server closes `4426` for an unsupported major.

## 10. The agent must never accept

The feed may only **open and extend timed windows on `campaign_ref`s**. It can never carry platform identifiers, mappings, configuration, credentials, code, or data requests. The agent has **no code path** that turns anything else received from Obsidio into an action. It must never accept or act on:

1. Any desired state or enable/pause/activate/deactivate/stop verb, or any window form other than `window_open` / `window_extend` as specified in §5.3 (no durations, dayparts, `extend_on_repeat` or channel settings as configuration; no shortening). An `ends_at` beyond the local maximum window length is clamped (§8.1).
2. Any platform, account, campaign, ad group, insertion order or entity identifier, or any mapping between `campaign_ref`s and such identifiers. A `campaign_ref` maps to nothing until the **local operator** maps it.
3. Any configuration change: feed URL, intervals, DRY_RUN, egress hosts, UI settings, connectors, auth slots, mappings, metric consent or channel lists. Catalogue content is display-only.
4. Any credential, token, key-rotation instruction or request for credentials. Rotation is done by the operator locally.
5. Any code, plugin, script, update URL, image reference or "upgrade now" instruction. `4426` only displays "update required".
6. Any request for data: metrics, cost, status, logs, mappings, accounts or diagnostics. The agent sends only what §4.2 lists; metrics go out solely because of **local** consent, never because the feed asked.
7. Any platform-state change driven by heartbeat content, catalogue content, an `event`, silence, or a close code.
8. Any message type not in §4.1, or any field not in this spec (discarded per §9).
9. Any invalid frame:
   - a non-UTC or naive timestamp;
   - `event_id` ≤ 0;
   - a `campaign_ref`, `spot_ref` or `window_id` that is not a canonical UUID;
   - a `detected_at` more than 5 min in the future of the agent clock;
   - a window with `ends_at <= detected_at`, or (on receipt) `ends_at <= now`.

A valid window can do only one thing: if the local operator has mapped its `campaign_ref`, make the **local** engine switch the **locally** mapped entities until `ends_at` (clamped to the local maximum), after which the agent restores baseline on its own.

## 11. Not in v3

| Item | Status |
|---|---|
| `aired_at` (the start of the airing, not the save time of the match) | A future minor version |
| Event or window retractions (a false detection deleted after emission) | Not supported |
| Google Ad Manager | Out of scope |

## Version history

| Version | Date | Change |
|---|---|---|
| 3.0 | 2026-11-15 | Campaign-level registration; feed-computed windows with an absolute `ends_at`, restored locally by the agent; the catalogue; consent-gated metrics intake (`POST /v3/metrics`) |
| 3.1 | 2026-11-16 | Clarifications, no wire break: `replay_truncated` ordering and the first-sync rule; catalogue `503`; withdrawals always accepted for an inactive registration; sending cadence and limits; `STALE_CONSENT`, `TOO_LARGE`, date and `granted_at` bounds; rows outside the flight refused; the per-platform metrics whitelist; the REST error body |
| 3.1 | 2026-11-18 | Clarification, no wire change: §5.5 rule 6 (nothing detected before a registration's activation) |
| 3.1 | 2026-11-27 | Clarification, no wire change: the connector sends counts + `cost` (+ `currency`) only and no rate; Meta video values as integer counts |
| 3.1 | 2026-12-10 | Clarification, no wire change: §8.9 DRY_RUN is on by default |

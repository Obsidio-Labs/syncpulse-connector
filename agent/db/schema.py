"""Versioned schema migrations for ``connector.db``.

Each entry in :data:`MIGRATIONS` is ``(version, sql)``. Versions are consecutive from 1, and a
migration is applied in the same transaction that bumps ``PRAGMA user_version``, so a failed
migration leaves the database exactly at the previous version. **Never edit a released
migration**: add a new one.

Conventions:
- Timestamps are TEXT in the feed wire form (UTC, milliseconds, ``Z``), produced by
  :func:`agent.feed.frames.format_utc`. That fixed width makes text order equal time order.
- Identifiers from the feed (``campaign_ref``, ``spot_ref``, ``window_id``) are canonical
  lowercase UUID text. Platform ids (``account_id``, ``entity_id``) are text as the platform
  writes them, already ``.strip()``-ed by the caller.
- The engine tables hold no secrets and no cost (credentials and the feed key stay in the
  encrypted store). Migration 5 adds the metrics tables: every metric value, cost
  included, is only ever stored inside the Fernet-encrypted ``metric_rows.payload``.

Invariants enforced by the database itself, so no caller can bypass them:
- One binding (one auth slot, one account) per platform per campaign_ref.
- An entity is identified by ``(platform, account_id, entity_id)``. It may
  appear at most once per binding, and never with both roles anywhere. The same role across
  several campaigns is allowed (any-open-window semantics live in the engine).
- A binding's platform and account are immutable. A role or account change is
  remove + add, so an UPDATE of those columns is refused.
- Entity rows carry the binding's platform and account (denormalised for the identity index);
  a trigger refuses a row whose copy disagrees with its binding.
"""

from __future__ import annotations

#: Platforms an entity may belong to (GAM is out of scope).
PLATFORMS = ("google_ads", "meta", "dv360", "tiktok")
ROLES = ("triggered", "untriggered")

_PLATFORM_CHECK = "platform IN ('google_ads','meta','dv360','tiktok')"
_ROLE_CHECK = "role IN ('triggered','untriggered')"

_V1 = f"""
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT
) STRICT;

-- Latest catalogue snapshot (§5.1, §8.6). Display-only. A campaign_ref missing from the
-- newest snapshot keeps its row with registered = 0 ("no longer registered").
CREATE TABLE catalogue (
    campaign_ref      TEXT PRIMARY KEY,
    campaign_name     TEXT NOT NULL,
    advertiser_name   TEXT NOT NULL,
    channels_json     TEXT NOT NULL,
    flight_start      TEXT,
    flight_end        TEXT,
    ads_json          TEXT NOT NULL,
    catalogue_version INTEGER NOT NULL,
    registered        INTEGER NOT NULL DEFAULT 1 CHECK (registered IN (0, 1)),
    first_seen_at     TEXT NOT NULL,
    last_seen_at      TEXT NOT NULL
) STRICT;

-- Local mapping: per campaign_ref and platform, one auth slot + account.
-- No foreign key to catalogue: a mapping outlives its catalogue entry (§8.6).
CREATE TABLE mapping_bindings (
    id           INTEGER PRIMARY KEY,
    campaign_ref TEXT NOT NULL,
    platform     TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    auth_slot_id TEXT NOT NULL,
    account_id   TEXT NOT NULL CHECK (length(account_id) > 0),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (campaign_ref, platform)
) STRICT;

CREATE TABLE mapping_entities (
    id            INTEGER PRIMARY KEY,
    binding_id    INTEGER NOT NULL REFERENCES mapping_bindings(id) ON DELETE CASCADE,
    platform      TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id    TEXT NOT NULL,
    entity_id     TEXT NOT NULL CHECK (length(entity_id) > 0),
    role          TEXT NOT NULL CHECK ({_ROLE_CHECK}),
    entity_name   TEXT,
    validated_status TEXT,
    validated_at  TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE (binding_id, entity_id)
) STRICT;
CREATE INDEX mapping_entities_identity
    ON mapping_entities (platform, account_id, entity_id);

CREATE TRIGGER mapping_entities_binding_copy_insert
BEFORE INSERT ON mapping_entities
WHEN NOT EXISTS (
    SELECT 1 FROM mapping_bindings b
    WHERE b.id = NEW.binding_id AND b.platform = NEW.platform AND b.account_id = NEW.account_id
)
BEGIN
    SELECT RAISE(ABORT, 'mapping entity platform/account must equal its binding');
END;

CREATE TRIGGER mapping_entities_one_role_insert
BEFORE INSERT ON mapping_entities
WHEN EXISTS (
    SELECT 1 FROM mapping_entities e
    WHERE e.platform = NEW.platform AND e.account_id = NEW.account_id
      AND e.entity_id = NEW.entity_id AND e.role <> NEW.role
)
BEGIN
    SELECT RAISE(ABORT, 'entity is already mapped with the other role');
END;

CREATE TRIGGER mapping_entities_immutable_identity
BEFORE UPDATE OF binding_id, platform, account_id, entity_id, role ON mapping_entities
BEGIN
    SELECT RAISE(ABORT, 'mapping entity identity and role are immutable (remove + add)');
END;

CREATE TRIGGER mapping_bindings_immutable_account
BEFORE UPDATE OF campaign_ref, platform, account_id ON mapping_bindings
BEGIN
    SELECT RAISE(ABORT, 'binding campaign/platform/account are immutable (remove + add)');
END;

-- Every replayable frame processed (§7.1 dedupe: event_id is the key). payload is the
-- allowlisted frame (FeedFrame.to_record), never the raw bytes.
CREATE TABLE feed_frames (
    event_id    INTEGER PRIMARY KEY CHECK (event_id > 0),
    type        TEXT NOT NULL CHECK (type IN ('event','window_open','window_extend')),
    payload     TEXT NOT NULL,
    received_at TEXT NOT NULL,
    decision    TEXT
) STRICT;
CREATE INDEX feed_frames_received_at ON feed_frames (received_at);

-- Windows (§8.1). ends_at is the clamped effective end; ends_at_raw the latest frame's own.
CREATE TABLE windows (
    window_id        TEXT PRIMARY KEY,
    campaign_ref     TEXT NOT NULL,
    spot_ref         TEXT NOT NULL,
    channel          TEXT NOT NULL,
    detected_at      TEXT NOT NULL,
    last_detected_at TEXT NOT NULL,
    ends_at          TEXT NOT NULL,
    ends_at_raw      TEXT NOT NULL,
    state            TEXT NOT NULL CHECK (state IN ('open','closed')),
    opened_event_id  INTEGER NOT NULL,
    last_event_id    INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    closed_at        TEXT,
    CHECK (ends_at > detected_at),
    CHECK (state = 'open' OR closed_at IS NOT NULL)
) STRICT;
CREATE INDEX windows_open_ends_at ON windows (state, ends_at);
CREATE INDEX windows_campaign ON windows (campaign_ref, state);

-- The entity set a window acts on, captured from the mapping at open (§8.1 step 3).
CREATE TABLE window_entities (
    window_id    TEXT NOT NULL REFERENCES windows(window_id) ON DELETE CASCADE,
    platform     TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    auth_slot_id TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    entity_id    TEXT NOT NULL,
    role         TEXT NOT NULL CHECK ({_ROLE_CHECK}),
    PRIMARY KEY (window_id, platform, account_id, entity_id)
) STRICT;

-- Per-entity engine state: what the engine wants, what it last saw, retry bookkeeping.
CREATE TABLE entity_state (
    platform           TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id         TEXT NOT NULL,
    entity_id          TEXT NOT NULL,
    auth_slot_id       TEXT NOT NULL,
    desired            TEXT CHECK (desired IN ('enabled','paused')),
    observed           TEXT,
    last_result        TEXT,
    last_error_code    TEXT,
    last_error_message TEXT,
    attempts           INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_retry_at      TEXT,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (platform, account_id, entity_id)
) STRICT;
"""

# v2 (window engine):
# - window_entities.result: the per-window pause-gate latch. 'ok' once that entity's windowed action
#   (triggered enable / untriggered pause) has succeeded in this window; 'failed' after a
#   failed attempt that may still be retried; NULL = not attempted yet. A platform's gate in a
#   window passes when every triggered row of that platform is 'ok' (§8.3). Once 'ok' a
#   row stays 'ok' for the life of the window, so a later failed re-assert never re-enables
#   untriggered entities mid-window (no flapping).
# - entity_state.role: the role the entity is managed with, kept so a removed entity can still
#   be restored to its baseline after it has left every mapping.
# - entity_state.last_attempt_at: when the engine last called the platform for it (display).
_V2 = f"""
ALTER TABLE window_entities ADD COLUMN result TEXT
    CHECK (result IS NULL OR result IN ('ok','failed'));
ALTER TABLE window_entities ADD COLUMN result_at TEXT;
CREATE INDEX window_entities_identity ON window_entities (platform, account_id, entity_id);
ALTER TABLE entity_state ADD COLUMN role TEXT CHECK (role IS NULL OR {_ROLE_CHECK});
ALTER TABLE entity_state ADD COLUMN last_attempt_at TEXT;
CREATE INDEX entity_state_due ON entity_state (next_retry_at);
"""

# v3: the persistent activity log, the connector's log of record.
# One row per received frame, platform call (reads included), engine decision, operator
# action and feed state change (agent/activity/). Append only: UPDATE and DELETE are refused
# by triggers, and every row carries ``hash = sha256(previous row's hash + canonical row)``
# (agent/activity/chain.py), so an edit, a removal or an insertion is detectable by walking
# the chain, even by someone who drops the triggers first. Nothing is pruned by time
#. ``detail`` is scrubbed JSON; ``actor_label`` is the IAP e-mail label, a
# display/audit value only. No secrets, no request or response bodies, no query strings.
_V3 = """
CREATE TABLE activity (
    id           INTEGER PRIMARY KEY CHECK (id > 0),
    ts           TEXT NOT NULL,
    kind         TEXT NOT NULL
        CHECK (kind IN ('frame','call','decision','operator','feed','runtime')),
    event        TEXT NOT NULL,
    actor        TEXT NOT NULL CHECK (actor IN ('feed','engine','closer','operator')),
    actor_label  TEXT,
    campaign_ref TEXT,
    window_id    TEXT,
    platform     TEXT,
    account      TEXT,
    entity       TEXT,
    event_id     INTEGER,
    http_method  TEXT,
    http_host    TEXT,
    http_path    TEXT,
    http_status  INTEGER,
    duration_ms  INTEGER,
    mutating     INTEGER NOT NULL DEFAULT 0 CHECK (mutating IN (0, 1)),
    code         TEXT,
    dry_run      INTEGER NOT NULL CHECK (dry_run IN (0, 1)),
    result       TEXT,
    summary      TEXT NOT NULL,
    detail       TEXT NOT NULL,
    hash         TEXT NOT NULL CHECK (length(hash) = 64)
) STRICT;
CREATE INDEX activity_ts ON activity (ts);
CREATE INDEX activity_campaign ON activity (campaign_ref, ts);

CREATE TRIGGER activity_append_only_update
BEFORE UPDATE ON activity
BEGIN
    SELECT RAISE(ABORT, 'the activity log is append-only');
END;

CREATE TRIGGER activity_append_only_delete
BEFORE DELETE ON activity
BEGIN
    SELECT RAISE(ABORT, 'the activity log is append-only');
END;
"""

# v4: local metric-sharing consent, stored here and sent by the sharing sender.
# ``metric_consent`` holds the current tick set per SyncPulse campaign (a JSON array
# of §4.3 metric names; ``[]`` = nothing shared any more) and ``granted_at``, the moment that
# set was saved (the §4.3 manifest's ``granted_at``). ``reconfirm_required`` = 1 means "the
# operator must confirm once more before the first send": migration 4 set it on every
# save (migration 7 added the confirmation that clears it). ``metric_consent_log`` is the
# append-only history of every change (UPDATE/DELETE refused by triggers). Consent is local
# only: no feed frame or catalogue field can write either table (§10); only the Settings UI
# path does.
_V4 = """
CREATE TABLE metric_consent (
    campaign_ref       TEXT PRIMARY KEY,
    metrics            TEXT NOT NULL
        CHECK (json_valid(metrics) AND json_type(metrics) = 'array'),
    granted_at         TEXT NOT NULL,
    reconfirm_required INTEGER NOT NULL DEFAULT 1 CHECK (reconfirm_required IN (0, 1)),
    updated_at         TEXT NOT NULL
) STRICT;

CREATE TABLE metric_consent_log (
    id           INTEGER PRIMARY KEY CHECK (id > 0),
    ts           TEXT NOT NULL,
    campaign_ref TEXT NOT NULL,
    change       TEXT NOT NULL CHECK (change IN ('grant','withdraw','change')),
    operator     TEXT NOT NULL,
    client       TEXT,
    before       TEXT NOT NULL CHECK (json_valid(before) AND json_type(before) = 'array'),
    after        TEXT NOT NULL CHECK (json_valid(after) AND json_type(after) = 'array'),
    granted_at   TEXT NOT NULL
) STRICT;
CREATE INDEX metric_consent_log_campaign ON metric_consent_log (campaign_ref, id);

CREATE TRIGGER metric_consent_log_append_only_update
BEFORE UPDATE ON metric_consent_log
BEGIN
    SELECT RAISE(ABORT, 'the metric consent log is append-only');
END;

CREATE TRIGGER metric_consent_log_append_only_delete
BEFORE DELETE ON metric_consent_log
BEGIN
    SELECT RAISE(ABORT, 'the metric consent log is append-only');
END;
"""

# v5: local metrics storage.
# - ``metric_rows``: one row per (platform, account, entity, account day). ``payload`` is the
#   Fernet token (key from HKDF over the store keyfile, agent/metrics/store.py) of the JSON of
#   every metric value of the row, cost and the platform's entity name included. Ids, the
#   date, the account time zone and currency, timestamps and the partial flag are plaintext
#   (needed for queries; ids are plaintext in the mapping tables already). A restate replaces
#   the row (upsert). Nothing collected is ever deleted.
# - ``metric_pulls``: one row per pull (a tick or a backfill chunk), with its result, §9.1
#   code, row count and platform operations; it drives the UI and the Google Ads guard.
# - ``account_facts``: currency + IANA time zone per account (cached, refreshed daily).
# - ``mapping_history``: the role each entity had and when (written by the mapping store in
#   the apply transaction; backfilled here from the current mapping). Removal and role
#   change close a row (a role change is remove + add), so the role on a given day is
#   always answerable (uplift and sharing need it).
# - ``metric_backfills``: one backfill per (campaign, platform, account, entity) mapping
#   (once per new mapping).
# - ``report_queries``: platform report objects the connector created (DV360 Bid Manager
#   queries), until they are deleted; a crash between create and delete is cleaned up at the
#   next tick. Only ids recorded here are ever deleted.
_V5 = f"""
CREATE TABLE metric_rows (
    platform    TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id  TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    date        TEXT NOT NULL CHECK (date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    timezone    TEXT NOT NULL,
    currency    TEXT,
    payload     BLOB NOT NULL,
    key_id      TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    pull_id     INTEGER NOT NULL,
    partial     INTEGER NOT NULL CHECK (partial IN (0, 1)),
    PRIMARY KEY (platform, account_id, entity_id, date)
) STRICT;
CREATE INDEX metric_rows_date ON metric_rows (platform, account_id, date);

CREATE TABLE metric_pulls (
    id           INTEGER PRIMARY KEY CHECK (id > 0),
    platform     TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    auth_slot_id TEXT,
    account_id   TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('tick','backfill')),
    date_from    TEXT,
    date_to      TEXT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    result       TEXT NOT NULL CHECK (result IN ('running','ok','failed','skipped')),
    code         TEXT,
    message      TEXT,
    entity_count INTEGER NOT NULL DEFAULT 0,
    row_count    INTEGER NOT NULL DEFAULT 0,
    operations   INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX metric_pulls_account ON metric_pulls (platform, account_id, id);

CREATE TABLE account_facts (
    platform   TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id TEXT NOT NULL,
    currency   TEXT NOT NULL CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
    timezone   TEXT NOT NULL CHECK (length(timezone) > 0),
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (platform, account_id)
) STRICT;

CREATE TABLE mapping_history (
    id           INTEGER PRIMARY KEY CHECK (id > 0),
    campaign_ref TEXT NOT NULL,
    platform     TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id   TEXT NOT NULL,
    entity_id    TEXT NOT NULL,
    role         TEXT NOT NULL CHECK ({_ROLE_CHECK}),
    entity_name  TEXT,
    added_at     TEXT NOT NULL,
    removed_at   TEXT,
    CHECK (removed_at IS NULL OR removed_at >= added_at)
) STRICT;
CREATE INDEX mapping_history_entity
    ON mapping_history (platform, account_id, entity_id, added_at);
CREATE INDEX mapping_history_campaign ON mapping_history (campaign_ref, platform);
CREATE UNIQUE INDEX mapping_history_one_open
    ON mapping_history (campaign_ref, platform, account_id, entity_id)
    WHERE removed_at IS NULL;

CREATE TRIGGER mapping_history_identity_immutable
BEFORE UPDATE OF campaign_ref, platform, account_id, entity_id, role, added_at
    ON mapping_history
BEGIN
    SELECT RAISE(ABORT, 'mapping history rows are closed, never rewritten');
END;

CREATE TRIGGER mapping_history_no_delete
BEFORE DELETE ON mapping_history
BEGIN
    SELECT RAISE(ABORT, 'mapping history is kept');
END;

INSERT INTO mapping_history
    (campaign_ref, platform, account_id, entity_id, role, entity_name, added_at, removed_at)
SELECT b.campaign_ref, e.platform, e.account_id, e.entity_id, e.role, e.entity_name,
       e.created_at, NULL
FROM mapping_entities e JOIN mapping_bindings b ON b.id = e.binding_id
ORDER BY e.id;

CREATE TABLE metric_backfills (
    campaign_ref TEXT NOT NULL,
    platform     TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id   TEXT NOT NULL,
    entity_id    TEXT NOT NULL,
    date_from    TEXT,
    date_to      TEXT,
    completed_at TEXT NOT NULL,
    note         TEXT,
    PRIMARY KEY (campaign_ref, platform, account_id, entity_id)
) STRICT;

CREATE TABLE report_queries (
    platform   TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id TEXT NOT NULL,
    query_id   TEXT NOT NULL CHECK (length(query_id) > 0),
    created_at TEXT NOT NULL,
    deleted_at TEXT,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    PRIMARY KEY (platform, query_id)
) STRICT;
"""

# v6: a seventh activity kind, ``report_query``: DV360 Bid
# Manager report-query create / run / delete calls (report objects, never an ad entity), so
# they are visible and filterable on /activity without counting as campaign changes. SQLite
# cannot change a CHECK in place, so the table is rebuilt: every row is copied unchanged (the
# hash chain is over the row values, so it still verifies), then the indexes and the
# append-only triggers are recreated. DROP TABLE's implicit delete fires no trigger.
_V6 = """
CREATE TABLE activity_v6 (
    id           INTEGER PRIMARY KEY CHECK (id > 0),
    ts           TEXT NOT NULL,
    kind         TEXT NOT NULL
        CHECK (kind IN ('frame','call','decision','operator','feed','runtime',
                     'report_query')),
    event        TEXT NOT NULL,
    actor        TEXT NOT NULL CHECK (actor IN ('feed','engine','closer','operator')),
    actor_label  TEXT,
    campaign_ref TEXT,
    window_id    TEXT,
    platform     TEXT,
    account      TEXT,
    entity       TEXT,
    event_id     INTEGER,
    http_method  TEXT,
    http_host    TEXT,
    http_path    TEXT,
    http_status  INTEGER,
    duration_ms  INTEGER,
    mutating     INTEGER NOT NULL DEFAULT 0 CHECK (mutating IN (0, 1)),
    code         TEXT,
    dry_run      INTEGER NOT NULL CHECK (dry_run IN (0, 1)),
    result       TEXT,
    summary      TEXT NOT NULL,
    detail       TEXT NOT NULL,
    hash         TEXT NOT NULL CHECK (length(hash) = 64)
) STRICT;

INSERT INTO activity_v6 SELECT * FROM activity ORDER BY id;

DROP TABLE activity;

ALTER TABLE activity_v6 RENAME TO activity;

CREATE INDEX activity_ts ON activity (ts);
CREATE INDEX activity_campaign ON activity (campaign_ref, ts);

CREATE TRIGGER activity_append_only_update
BEFORE UPDATE ON activity
BEGIN
    SELECT RAISE(ABORT, 'the activity log is append-only');
END;

CREATE TRIGGER activity_append_only_delete
BEFORE DELETE ON activity
BEGIN
    SELECT RAISE(ABORT, 'the activity log is append-only');
END;
"""

# v7: metrics sharing.
# - ``metric_consent`` gains ``confirmed_metrics`` (the tick set the operator last confirmed on
#   the "Confirm and start sharing" page; NULL = never confirmed) and ``confirmed_at``. What is
#   sent is ``confirmed_metrics`` ∩ ``metrics``: a removal applies at once, an addition waits
#   for a confirm. ``confirmed_at`` is the wire ``granted_at``.
# - ``metric_consent_log`` gains the ``confirm`` change (rebuilt: a CHECK cannot change in
#   place; rows are copied unchanged; DROP TABLE fires no trigger).
# - ``metric_share_ledger``: per (campaign, metric), whether the feed may hold its values
#   (``held`` = 1 after a delivered manifest named it; 0 after one that left it out). A
#   withdrawal is queued only for a held metric.
# - ``metric_share_outbox``: the pending withdrawal per campaign (the reduced manifest),
#   retried until delivered, across restarts.
# - ``metric_share_state``: per campaign, the last delivered manifest, the last result and a
#   block (``STALE_CONSENT`` until re-confirmed; ``FORBIDDEN`` / ``METRICS_REJECTED`` until the
#   next tick) shown as dashboard alerts.
# - ``metric_refreshes``: the last "Refresh now" per account (once per 15 min).
_V7 = f"""
ALTER TABLE metric_consent ADD COLUMN confirmed_metrics TEXT
    CHECK (confirmed_metrics IS NULL OR (json_valid(confirmed_metrics)
           AND json_type(confirmed_metrics) = 'array'));

ALTER TABLE metric_consent ADD COLUMN confirmed_at TEXT;

CREATE TABLE metric_consent_log_v7 (
    id           INTEGER PRIMARY KEY CHECK (id > 0),
    ts           TEXT NOT NULL,
    campaign_ref TEXT NOT NULL,
    change       TEXT NOT NULL CHECK (change IN ('grant','withdraw','change','confirm')),
    operator     TEXT NOT NULL,
    client       TEXT,
    before       TEXT NOT NULL CHECK (json_valid(before) AND json_type(before) = 'array'),
    after        TEXT NOT NULL CHECK (json_valid(after) AND json_type(after) = 'array'),
    granted_at   TEXT NOT NULL
) STRICT;

INSERT INTO metric_consent_log_v7 SELECT * FROM metric_consent_log ORDER BY id;

DROP TABLE metric_consent_log;

ALTER TABLE metric_consent_log_v7 RENAME TO metric_consent_log;

CREATE INDEX metric_consent_log_campaign ON metric_consent_log (campaign_ref, id);

CREATE TRIGGER metric_consent_log_append_only_update
BEFORE UPDATE ON metric_consent_log
BEGIN
    SELECT RAISE(ABORT, 'the metric consent log is append-only');
END;

CREATE TRIGGER metric_consent_log_append_only_delete
BEFORE DELETE ON metric_consent_log
BEGIN
    SELECT RAISE(ABORT, 'the metric consent log is append-only');
END;

CREATE TABLE metric_share_ledger (
    campaign_ref       TEXT NOT NULL,
    metric             TEXT NOT NULL CHECK (length(metric) > 0),
    held               INTEGER NOT NULL CHECK (held IN (0, 1)),
    first_delivered_at TEXT NOT NULL,
    last_delivered_at  TEXT NOT NULL,
    released_at        TEXT,
    PRIMARY KEY (campaign_ref, metric)
) STRICT;

CREATE TABLE metric_share_outbox (
    campaign_ref    TEXT PRIMARY KEY,
    manifest        TEXT NOT NULL CHECK (json_valid(manifest) AND json_type(manifest) = 'array'),
    granted_at      TEXT NOT NULL,
    queued_at       TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    last_status     INTEGER,
    last_code       TEXT
) STRICT;

CREATE TABLE metric_share_state (
    campaign_ref         TEXT PRIMARY KEY,
    delivered_manifest   TEXT CHECK (delivered_manifest IS NULL OR
        (json_valid(delivered_manifest) AND json_type(delivered_manifest) = 'array')),
    delivered_granted_at TEXT,
    last_attempt_at      TEXT,
    last_ok_at           TEXT,
    last_status          INTEGER,
    last_code            TEXT,
    last_rows            INTEGER,
    blocked              TEXT CHECK (blocked IS NULL OR
        blocked IN ('STALE_CONSENT','FORBIDDEN','METRICS_REJECTED')),
    blocked_at           TEXT,
    blocked_message      TEXT
) STRICT;

CREATE TABLE metric_refreshes (
    platform     TEXT NOT NULL CHECK ({_PLATFORM_CHECK}),
    account_id   TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    PRIMARY KEY (platform, account_id)
) STRICT;
"""

# Migration 8: the lapsed-flight stop.
# - ``metric_share_state.lapsed_at``: the time of the first feed ``403`` to a row send while
#   the campaign was no longer registered in the catalogue (its flight lapsed before this
#   connector saw the new end). While it is set and the campaign stays unregistered, no row
#   send is made (withdrawals continue) and collection stops 7 days after it. It is cleared
#   when the campaign is registered again or a row send is delivered.
_V8 = """
ALTER TABLE metric_share_state ADD COLUMN lapsed_at TEXT;
"""

#: (version, sql). Append only.
MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, _V1), (2, _V2), (3, _V3), (4, _V4), (5, _V5), (6, _V6), (7, _V7), (8, _V8),
)

#: The schema version this build writes.
LATEST_VERSION = MIGRATIONS[-1][0]

#: Tables the schema creates (used by tests and the startup self-check).
TABLES = (
    "meta",
    "catalogue",
    "mapping_bindings",
    "mapping_entities",
    "feed_frames",
    "windows",
    "window_entities",
    "entity_state",
    "activity",
    "metric_consent",
    "metric_consent_log",
    "metric_rows",
    "metric_pulls",
    "account_facts",
    "mapping_history",
    "metric_backfills",
    "report_queries",
    "metric_share_ledger",
    "metric_share_outbox",
    "metric_share_state",
    "metric_refreshes",
)

__all__ = ["MIGRATIONS", "LATEST_VERSION", "TABLES", "PLATFORMS", "ROLES"]

# SyncPulse Connector: what it does, what it can't do, and how to check

This page is for the people who decide whether an agency may install the SyncPulse Connector:
your IT or security reviewer, and your legal or data-protection reviewer. It describes the
connector as built. Every statement about the connector is enforced by its code, and most end
with a **Check:** line saying how you can confirm it yourself, without trusting us. The test
names given are in this repository's `tests/` folder; you can run the suite yourself
([BUILDING.md](../BUILDING.md#running-the-tests)).

A few statements are about **Obsidio's side** (the feed service and SyncPulse). They are
marked **Obsidio side**: they are described by the [protocol](protocol.md) and are Obsidio's
commitments, but you can't check them from this repository.

Contents:

1. [In one paragraph](#1-in-one-paragraph)
2. [Where it runs and who holds what](#2-where-it-runs-and-who-holds-what)
3. [What Obsidio's feed can make it do, and what it can't](#3-what-obsidios-feed-can-make-it-do-and-what-it-cant)
4. [What leaves your cloud](#4-what-leaves-your-cloud)
5. [Network](#5-network)
6. [Software supply chain and licence](#6-software-supply-chain-and-licence)
7. [Records and integrity](#7-records-and-integrity)
8. [Operations](#8-operations)
9. [Known limits and trade-offs](#9-known-limits-and-trade-offs)
10. [Data protection: a factual description](#10-data-protection-a-factual-description)
11. [Reporting a security issue](#11-reporting-a-security-issue)

---

## 1. In one paragraph

The SyncPulse Connector runs **in your own Google Cloud project**. Obsidio's feed
(`feed.obsidiolabs.com`) tells it when one of your TV spots aired, as a **window** with an end
time ("campaign X: a window is open until 20:47"). During the window the connector switches
**the ad-platform campaigns you mapped** to that SyncPulse campaign: your *triggered* campaigns
on, your *untriggered* campaigns paused. At the end time it puts them back, on its own. It uses
**your** platform logins, which never leave your project. Obsidio decides *when*; you decide
*what*.

## 2. Where it runs and who holds what

The install creates a small virtual machine with **no public internet address**, a data disk,
and a web entrance protected by Google's Identity-Aware Proxy (IAP), all in your project
([SETUP.md §3A](../SETUP.md#3a-google-cloud-the-customer-install)). Everything below lives on
that data disk.

| What | Stored where | Who can read it | Leaves your cloud? |
|---|---|---|---|
| Platform logins (tokens, OAuth client secrets) and the feed key | Encrypted store on the data disk | The connector; your project's owners (they control the disk) | No. The feed key is sent to Obsidio only as the login header of the feed connection |
| Platform account ids, campaign ids and names, your mapping | `connector.db` on the data disk | The connector's admins (page behind IAP + the connector's admin password) | No, unless you share metrics (section 4) |
| Windows and detections received from Obsidio | `connector.db` | The connector's admins | No |
| Daily metrics and cost of your mapped campaigns | `connector.db`, values encrypted | The connector's admins (Reports page) | Only what you tick and confirm (section 4) |
| Activity log (every message, call, decision and sign-in) | `connector.db`, append-only | The connector's admins | No |
| Connector admin password | A scrypt hash on the data disk | Nobody can read the password back | No |

- **Your project's owners control the disk**, so they can read everything on it, encrypted
  store included (section 9).
- **Obsidio has no access to your project or to the connector.** The install grants project
  access to nobody; its two service accounts have no project roles; only the Google accounts
  you list (by default, the person who ran the install) can open the connector's page, and
  they also need the connector's own admin password. **Check:** `deploy/gcp/install.sh`;
  `tests/test_gcp_scripts.py::test_first_install_creates_the_expected_resources`; in the
  console, IAM and **Security → Identity-Aware Proxy** for the `syncpulse-ui` service.
- **Secrets are write-only.** Once saved, a token is never shown again, not even to an admin.
  **Check:** `tests/test_ui_server.py::test_no_secret_ever_appears_in_any_html_response`.

## 3. What Obsidio's feed can make it do, and what it can't

**What it can do.** The feed can send exactly two kinds of instruction-like messages,
`window_open` and `window_extend`, each naming one of your SyncPulse campaigns by an opaque
reference and giving an end time. If you mapped that campaign, the connector switches the
campaigns you mapped (per platform: triggered on first, then untriggered paused once all the
triggered ones are on) until the end time.

**What it can't do**, enforced by the connector's code ([protocol §10](protocol.md#10-the-agent-must-never-accept)):

- **Choose campaigns.** The feed can't name an ad account, campaign or insertion order. Such
  fields are dropped before anything else happens. A window for a campaign you haven't mapped
  is recorded and does nothing. **Check:** `tests/test_feed_frames.py` (one test group per
  item of protocol §10), `tests/test_engine_intake.py::test_unmapped_campaign_is_recorded_only`.
- **Change settings or credentials.** The feed can't change the feed address, DRY RUN, the
  window limit, the allowed hosts, logins, mappings or what you share. Such messages are
  dropped and logged. **Check:** `tests/test_feed_frames.py::test_10_3_to_10_6_instruction_types_are_dropped`.
- **Ask for data.** The connector never answers a request for metrics, logs, accounts or
  status. It sends Obsidio only what section 4 lists. **Check:**
  `tests/test_consent.py::test_frames_and_catalogue_naming_metrics_change_nothing`,
  `tests/test_sharing.py::test_frames_catalogue_and_heartbeats_make_nothing_due`.
- **Change budgets, bids, targeting or ads.** The connector only turns the mapped campaigns
  (DV360: insertion orders) on and off. It reads the current status first and does nothing if
  it is already right. **Check:** the platform connectors in `agent/connectors/` (their only
  write is the status change); `tests/test_meta_connector.py`, `test_dv360_connector.py`,
  `test_tiktok_connector.py`, `test_connectors_google_ads.py` ("mutates once" / "skipped"
  tests).
- **Switch anything through silence.** There is no "stop" message. If the feed goes quiet,
  nothing changes; open windows still end on time. Heartbeats, the campaign list and
  connection errors never change a campaign. **Check:**
  `tests/test_feed_client.py::test_silence_reconnects_and_never_changes_platform_state`,
  `tests/test_feed_frames.py::test_10_7_only_window_frames_can_open_a_window`.
- **Stop or delay the restore.** Every window is saved to disk **before** anything is
  switched. At the end time the connector pauses the triggered campaigns and re-enables the
  untriggered ones, even if the feed is unreachable, even after a restart, and even if pausing
  a triggered campaign failed. A failing restore is retried at least every 5 minutes, forever,
  and shown as an alert. **Check:**
  `tests/test_engine_intake.py::test_open_persists_window_entities_frame_and_cursor_together`,
  `tests/test_engine_closer.py::test_offline_no_feed_for_the_whole_window_restore_at_ends_at`,
  `tests/test_engine_closer.py::test_untriggered_reenabled_even_when_triggered_pause_fails`,
  the crash tests in `tests/test_engine_killpoints.py`.
- **Make a window long.** Each window is cut to a **local maximum length**: 60 minutes by
  default, shorter if you set it on the Settings page (1–60 minutes). A repeat airing can make
  a window longer, never shorter, and each extension is bounded by a real detection. **Check:**
  `tests/test_engine_intake.py::test_clamp_to_local_max_with_warning`,
  `tests/test_max_window_setting.py`; Settings shows the active value and where it comes from.

**Worst case.** A faulty or compromised feed could open windows on your mapped campaigns over
and over. Then your triggered campaigns would run, and your untriggered ones would stay
paused, for longer than the TV airings justify. That is bounded by your mapping (nothing
unmapped is ever touched) and by the window limit, and every window is visible on the
dashboard and in the activity log.

**The safe off-switches**, in order of preference:

- **Remove the mapping** of a campaign on its page. Its campaigns go back to their normal
  state at once, and later windows for it do nothing. **Check:**
  `tests/test_engine_mapping_store.py::test_removed_triggered_entity_returns_to_baseline_immediately`.
- **Have the feed key revoked** (ask Obsidio). The connector stops listening to the feed and
  **keeps restoring** every open window at its end time. **Check:**
  `tests/test_runtime.py::test_fatal_close_stops_the_feed_but_restores_still_happen`.
- **Not** stopping the connector: a stopped connector restores only when it starts again (it
  does so first thing at start-up, before connecting to the feed).

## 4. What leaves your cloud

**Always, to Obsidio's feed only:**

- the feed key, as the login header of each connection;
- the protocol version header and the connector's version (in the `User-Agent`);
- the replay position (a number Obsidio issued: "I have everything up to message N");
- a heartbeat every 60 seconds with exactly three facts: the connector version, its uptime in
  seconds, and the delay between a detection and its arrival;
- unavoidably, the connection's source address (your install's outbound address) and timing.

Obsidio does **not** learn which campaigns you mapped (unless you share metrics for them, below),
what the connector switched, or whether a window switched anything: the connector sends no acknowledgements or status. **Check:**
`tests/test_feed_client.py::test_handshake_headers_subscribe_first_with_cursor_then_heartbeats`;
[protocol §4.2](protocol.md#42-agent--feed-websocket).

**Only if you tick metrics for a campaign and confirm them** (on the campaign's page; nothing
is ticked by default):

- for that campaign's mapped campaigns: platform, campaign id (DV360: insertion order id),
  name, role (triggered or untriggered), and for each day: the date, the ad account's time
  zone, the ticked **daily counts** (impressions, clicks, video views, engagements, …) and, if
  you ticked it, **cost with its currency**;
- only the days each campaign was mapped, and only inside the SyncPulse campaign's flight;
- **no rates** (CTR, view rate, …), no budgets, no bids, no account ids, no logins.

The page says, next to the boxes: "Sharing metrics also shares the IDs and names of the mapped
campaigns." A new tick sends nothing until you press **Confirm and start sharing** on a page
that lists every metric and campaign that will be shared. Sharing works the same in DRY RUN.
Each send is one activity-log row (campaign, metric names, number of rows, result), never the
values. **Check:** `tests/test_sharing.py::test_nothing_is_sent_before_confirmation`,
`test_rows_carry_only_consent_and_platform_list_counts_and_cost`,
`test_one_activity_row_per_request_without_values_ids_or_names`,
`tests/test_ui_consent.py::test_zero_metrics_requests_with_metrics_ticked_over_websocket`;
the feed code can't reach the consent code:
`tests/test_consent.py::test_no_feed_or_engine_code_can_reach_consent`. In the activity log,
filter by kind **feed** for the `metrics_sent` rows.

**Withdrawing.** Un-ticking a metric applies at once: the connector stops sending it and sends
Obsidio a deletion request, retried (also across restarts) until it is delivered. **Check:**
`tests/test_sharing.py::test_withdrawal_retries_with_backoff_and_survives_a_restart`. **Obsidio
side:** on receipt, the feed deletes every stored value of that metric for that campaign; when
nothing is left ticked, it deletes the rows entirely, campaign ids and names included
([protocol §4.3](protocol.md#43-rest)).

**Never:** platform logins, account ids, the mapping of campaigns you don't share, metrics or
cost you didn't tick, the activity log.

**How shared metrics appear in SyncPulse (Obsidio side).** Shared metrics are shown next to
the TV airings of the campaign, to Obsidio staff, and to your agency's SyncPulse users once
agency logins are available. Rates (CTR, view rate, cost per view, …) are calculated from the
shared counts; a figure built on a metric you didn't share shows "—", never 0; costs in
different currencies are never added together. Shared metrics are kept until you withdraw
them. The feed's backups are encrypted.

## 5. Network

**Nothing listens on the internet.** The VM has no public address. The connector's page
(port 8181) accepts connections only from the install's IAP-protected Cloud Run entrance and
from Google's IAP tunnel range (the Cloud Shell fallback); SSH is open only to that IAP range
(used by the install scripts, through IAP, with your Google account). **Check:**
`tests/test_gcp_scripts.py::test_the_vm_has_no_public_address_and_runs_dry_run_by_digest`;
`deploy/gcp/README.md` (rule table).

**Outbound, two layers.** The connector may contact only the hosts below, over https on port
443. The list is fixed in the connector's code (`agent/net/egress.py`); no setting adds a
platform host. The feed host is the only entry that comes from configuration.

<!-- egress-allowlist:start -->
- `feed.obsidiolabs.com`: the Obsidio feed.
- `googleads.googleapis.com`: the Google Ads API.
- `oauth2.googleapis.com`: Google sign-in and token refresh (Google Ads, DV360).
- `displayvideo.googleapis.com`: the DV360 API.
- `doubleclickbidmanager.googleapis.com`: DV360 metrics reports.
- `storage.googleapis.com`: the DV360 metrics report download.
- `graph.facebook.com`: the Meta API.
- `business-api.tiktok.com`: the TikTok API.
<!-- egress-allowlist:end -->

1. **In the connector, on every request.** Each platform's client may reach only its own
   platform's hosts (the Meta client, which carries the Meta token, only `graph.facebook.com`).
   Links taken from a platform's answer are checked before they are followed. A refused
   request never leaves the machine and is written to the activity log with the result
   `refused`. A second check refuses DNS lookups of names outside the list. **Check:**
   Settings → **Network** shows the active list; `tests/test_egress.py` (including
   `test_no_code_in_agent_creates_a_client_outside_the_factory` and
   `test_meta_paging_next_to_a_foreign_host_is_refused_and_the_token_never_sent`).
   The token refresh made inside the Google Ads library is pointed at `oauth2.googleapis.com`
   by the connector (the library's own default is another Google host, outside the list), and
   every endpoint a platform library defaults to is checked against the list. **Check:**
   `tests/test_library_endpoints.py`.
2. **In your Google Cloud network.** The install's firewall policy lets the VM open https
   connections only to the feed, `graph.facebook.com` and `business-api.tiktok.com` (by name),
   and to Google's private API address block (`199.36.153.8/30`, Private Google Access) for the
   Google hosts and the install's own image registry. Everything else is **denied and
   logged**. **Check:** `tests/test_gcp_scripts.py::test_the_egress_rules_allow_only_the_allowlist`,
   `test_lib_fqdns_equal_the_connector_allowlist`; the firewall-log query below.

**What the network layer can't do:** Google's private block serves every Google API, so the
firewall can't tell one Google API from another. The exact Google host is enforced by the
connector itself (layer 1). The connector's DNS check doesn't see the Google Ads library's
network channel, which resolves names outside Python; the firewall covers it (it can connect
only where the policy allows).

**How to check the traffic yourself:**

- **Activity log.** Every platform call is a row with method, host, path and result (reads
  included). Export it as JSONL, then:
  `jq -r 'select(.http_host) | .http_host' activity.jsonl | sort | uniq -c` lists every host
  contacted, and `jq -c 'select(.result == "refused")' activity.jsonl` every refused request.
  The **Mutating calls only** filter lists the calls that changed something on a platform
  (empty in DRY RUN).
- **Firewall log.** In Cloud Shell (replace `<project>`; the policy is `syncpulse-fw` unless
  you chose another prefix):

  ```
  gcloud logging read 'logName="projects/<project>/logs/compute.googleapis.com%2Ffirewall" AND jsonPayload.rule_details.reference:"firewallPolicy:syncpulse-fw" AND jsonPayload.disposition="DENIED"' --project=<project> --freshness=1d --format='table(timestamp,jsonPayload.connection.dest_ip,jsonPayload.connection.dest_port,jsonPayload.rule_details.priority)'
  ```

  Expected: nothing from the connector. Without the `DENIED` condition it lists every allowed
  connection ([SETUP.md §15](../SETUP.md#checking-the-connectors-network-traffic-yourself)
  explains the rule numbers).

## 6. Software supply chain and licence

- **Signed images, deployed by digest.** Each release is built by the public GitHub workflow
  in this repository (`.github/workflows/release.yml`) and signed with Sigstore cosign
  (keyless: the signature names the workflow and the release tag). The install script checks
  both images' signatures before it changes anything, copies them into your project's own
  image registry, checks the copies are identical, and runs them only by digest (a fingerprint
  of the exact image). A failed check stops the install before any machine is created.
  **Check:** `tests/test_gcp_scripts.py::test_images_are_verified_then_copied_and_compared_before_any_vm`,
  `test_a_bad_signature_stops_before_any_vm`; run `cosign verify` yourself
  ("Verify before you deploy" in [SETUP.md §3A](../SETUP.md#3a-google-cloud-the-customer-install)).
- **SBOM and provenance.** Each image carries a signed list of every software package in it
  (SPDX SBOM) and a signed SLSA build provenance statement (which workflow built it, from
  which commit), both signed keylessly by the same release workflow. **Check:** `cosign
  verify-attestation --type spdxjson` and `cosign verify-attestation --type slsaprovenance1`
  (step 4 of "Verify before you deploy" in SETUP.md; the release notes list both with the
  values filled in). Releases built while the repository is public also carry GitHub's own
  attestation: `gh attestation verify oci://ghcr.io/obsidio-labs/syncpulse-connector@<digest>
  --repo Obsidio-Labs/syncpulse-connector`.
- **Pinned inputs; rebuild it yourself.** The base image is pinned by digest and every Python
  package by version and hash. Rebuilding a release tag gives the same package set (we don't
  promise a bit-identical image). **Check:** `tests/test_release_files.py`;
  [BUILDING.md](../BUILDING.md).
- **Licence.** The connector is published under the **Elastic License 2.0** (© ARALIA GROUP
  SRL (Obsidio Labs)), in [LICENSE](../LICENSE). You may use, copy, distribute and change
  it, including in production inside your organisation. You may not provide it to third
  parties as a hosted or managed service, circumvent any licence-key functionality, or remove
  or obscure licensing, copyright or other notices. The full source is public, so your
  reviewers can read every line that runs.

## 7. Records and integrity

- **Activity log.** Every message received from Obsidio, every call to an ad platform (reads
  too), every engine decision, every sign-in and every change an admin makes is a row in the
  connector's activity log. Rows can't be changed or deleted (database triggers refuse it),
  and each row carries a hash of the one before it, so a changed, removed or inserted row is
  detected. Once a day the connector writes the latest hash to its system log, so an outside
  copy exists. **Check:** **Activity → Verify log integrity** in the page, or
  `python -m agent.activity verify --store-dir /data/store` on the VM;
  `tests/test_activity_persistent.py::test_verify_fails_at_exactly_the_altered_row`. Exports
  (CSV / JSONL) carry the chain and can be verified with `python -m agent.activity
  verify-export FILE`.
- **No secrets in logs.** Rows hold method, host and path only: never tokens, query strings or
  bodies; secret-shaped strings are removed before anything is written. **Check:**
  `tests/test_logging_hardening.py`, `tests/test_activity_persistent.py::test_rows_are_scrubbed_before_they_are_written`.
- **Nothing is deleted by age** on the connector: the activity log, received messages and
  metrics are kept until you remove the install with its data.

## 8. Operations

- **DRY RUN by default.** A new install reads your platforms, decides exactly what it would
  do, logs "DRY RUN: would …", and switches nothing. A banner shows on every page. **Check:**
  `tests/test_runtime.py::test_dry_run_makes_no_mutation`; the **Mutating calls only** filter
  stays empty.
- **Going live** is a configuration change made together with Obsidio; there is no switch in
  the connector's page, and the feed can't change it. **Check:**
  `tests/test_max_window_setting.py::test_settings_explains_dry_run_without_a_switch`,
  `tests/test_golive.py::test_the_page_lists_the_checks_and_has_no_switch`, protocol §10
  item 3. On Google Cloud the change is `deploy/gcp/mode.sh`, run in your own Cloud Shell during
  the go-live call: you type the project id and the word `LIVE`; it waits until no window is
  open, restarts the connector and checks the mode it reports. The mode is stored on your VM
  (its metadata and start-up file), so it survives restarts and updates; a new install is
  always DRY RUN. **Check:**
  `tests/test_gcp_scripts.py::test_going_live_needs_the_project_id_and_the_word_live`,
  `test_the_live_mode_survives_a_reboot_and_an_update`, `test_a_fresh_install_is_dry_run`.
- **Going back to DRY RUN** needs only the project id and **always waits until every open
  window has ended**; it can't be forced, because a window's restore under DRY RUN would only
  be simulated and its campaigns would stay switched. To stop new windows at once, remove the
  mapping or have the feed key revoked (section 3): open windows still restore for real.
  **Check:** `tests/test_gcp_scripts.py::test_going_back_to_dry_run_refuses_force`,
  `test_going_back_to_dry_run_always_waits_for_open_windows`.
- **Every mode change is recorded.** At each start the connector compares its mode with the
  one it last ran in and writes one hash-chained `dry_run_changed` row to the activity log
  (from, to, time), also on the first start. **Check:**
  `tests/test_dry_run_changed.py::test_each_change_writes_exactly_one_chained_row`,
  `test_first_start_records_the_initial_mode`.
- **Go-live checks.** **Setup → Go-live checks** lists what should be true first (feed
  connected, every campaign mapped, no failing restore, a window seen per mapping, the OS age)
  and, on a button, checks with read-only calls that every mapped login may switch, not only
  read. Nothing is stored. **Check:**
  `tests/test_golive.py::test_a_mapped_campaign_and_its_platform_checks`.
- **Updates never interrupt a window.** `update.sh`, `restore.sh` and `uninstall.sh` first ask
  the connector whether a window is open and wait until none is (or stop). `update.sh`
  snapshots the data disk before changing anything. **Check:**
  `tests/test_gcp_scripts.py::test_update_waits_for_open_windows_to_end`,
  `test_restore_never_stops_the_vm_during_an_open_window`,
  `test_uninstall_refuses_while_a_window_is_open`.
- **Operating-system updates.** The VM runs Google's Container-Optimized OS with its automatic
  updates **off** on purpose: they restart the machine at a time of their own choosing, which
  could be during a window. Instead `update.sh` (with every release, or `--os-only` on its own)
  moves the VM to the newest image of Google's `cos-stable` family: it waits until no window is
  open, snapshots the data disk, makes a new boot disk from that image (the data disk, the
  internal address, the labels and the service account stay), restarts, and puts the previous
  boot disk back by itself if the connector doesn't come up healthy. The connector page shows a
  notice when the last update or check is more than 30 days old; `status.sh` shows the image's
  publish date and the newest one. **Check:**
  `tests/test_gcp_scripts.py::test_a_newer_os_image_swaps_the_boot_disk_after_a_snapshot`,
  `test_a_new_os_image_that_fails_the_health_check_is_swapped_back`,
  `test_the_os_refresh_never_stops_the_vm_during_an_open_window`,
  `tests/test_dry_run_changed.py::test_the_notice_counts_from_the_last_refresh_or_check`.
- **Backups.** The data disk is snapshotted daily (kept 7 days). `restore.sh` puts the disk
  back to a snapshot, after taking a safety snapshot of the current one, and checks the
  activity log on the restored disk. Uninstalling keeps the disk and its snapshots unless you
  ask for them to be deleted and type a confirmation. **Check:**
  `tests/test_gcp_scripts.py::test_restore_replaces_the_disk_from_the_snapshot`,
  `test_uninstall_keeps_the_data_and_removes_the_rest`.
- **After a crash or restart** the connector first closes every window that ended meanwhile,
  then puts every mapped campaign back where it should be, and only then connects to the feed.
  **Check:** `tests/test_runtime.py::test_start_order_closer_then_reassert_then_feed`.
- **Cost:** about **$20–21 a month** in Google Cloud charges, measured on a test install in
  December 2026 at Google's list prices in `europe-west1` (machine about $13.50, outbound
  access about $4.70, disks about $2, private DNS zones $0.40). Your bill may differ.

## 9. Known limits and trade-offs

- **The key that decrypts the logins sits on the same disk.** The encrypted store protects
  against reading a single file, not against someone who holds the whole disk or a snapshot
  of it. Protect the project, its disks and snapshots as you protect the logins themselves.
- **The network layer can't tell Google APIs apart** (section 5); the connector's own check
  can.
- **Platform testing so far.**

  | Platform | Switched entity | Tested |
  |---|---|---|
  | Meta | campaign | switching proven live on a real ad account (December 2026); before that, live in DRY RUN: sign-in check, campaign lists, mapping checks, windows and metric pulls |
  | Google Ads | campaign | tested against simulated platforms; live check pending |
  | DV360 | insertion order | tested against simulated platforms; live check pending |
  | TikTok | campaign | tested against simulated platforms; live check pending |

  The Google Cloud install itself (install, update, restore, uninstall, firewall in enforce
  mode) has been run live on a test project.
- **Obsidio-side statements** (how the feed stores and deletes shared metrics, how SyncPulse
  shows them, backups) can't be checked from this repository.

## 10. Data protection: a factual description

This section describes, as facts, what data the connector processes and where. It is written
to help your data-protection officer; **it is not legal advice**, and it doesn't assign legal
roles.

| Data | Examples | Where it is processed | Who can access it |
|---|---|---|---|
| Platform logins | OAuth tokens and client secrets, Meta / TikTok tokens | Your VM (encrypted store), in your project's region (default `europe-west1`) | Your connector admins and project owners |
| Your staff's activity | Admin sign-ins; the IP address and, behind IAP, the Google account e-mail of each admin action, in the activity log | Your VM | Your connector admins. Exports can leave out IP addresses and e-mails ("Omit IP addresses and emails") |
| Campaign data | Ad account ids, campaign ids, names, on/off status, your mapping | Your VM; the ad platforms (with your logins) | Your connector admins |
| Campaign metrics | Daily aggregated counts and cost per campaign; no data about individual people | Your VM (encrypted) | Your connector admins |
| TV data from Obsidio | Campaign, advertiser, ad and channel names; airing times | Your VM | Your connector admins |
| Sent to Obsidio, always | The feed key; the connection's source address; connector version, uptime, feed delay | Obsidio's feed | Obsidio |
| Sent to Obsidio, only if you confirm sharing | Daily counts and cost of the mapped campaigns, with their ids and names | Obsidio's feed and SyncPulse (Obsidio side: kept until withdrawn) | Obsidio staff; your agency's SyncPulse users once agency logins are available |

- **Obsidio receives** the connection facts above and, only if you confirm it per campaign,
  the shared metrics. Obsidio has no access to your project, the connector's page, its logs or
  its data.
- **Google Cloud** runs the install as your infrastructure provider, under your own Google
  Cloud agreement. The connector's own log stays on the VM (no logging role); the firewall
  logs (connection addresses, no content) go to your project's Cloud Logging.
- **The ad platforms** (Google, Meta, TikTok) are reached with your own logins, under your
  existing agreements with them.
- **Retention:** on the connector, nothing is deleted by age (section 7); disk snapshots are
  kept 7 days. On Obsidio's side: the feed keeps its message history for replay for 7 days;
  shared metrics are kept until you withdraw them.

## 11. Reporting a security issue

Please report security issues privately, as described in [SECURITY.md](../SECURITY.md).

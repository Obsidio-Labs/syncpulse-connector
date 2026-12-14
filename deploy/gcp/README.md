# Google Cloud install: how the scripts work

The customer steps are in [SETUP.md §3A](../../SETUP.md#3a-google-cloud-the-customer-install). This page
is for IT reviewers and for troubleshooting.

```
browser ──https──▶ IAP ──▶ Cloud Run "<prefix>-ui"  (deploy/ui-proxy, Direct VPC egress)
                              │ subnet <prefix>-proxy <base>.1.0/26
                              ▼
                   VM "<prefix>-connector" <base>.0.10:8181  (COS, no public IP, data disk)
                              │ Cloud NAT, outbound only, through the firewall policy:
                              ▼ allowlist hosts only, everything else denied and logged
                   feed.obsidiolabs.com, Meta, TikTok (by name);
                   Google APIs + the image registry via private.googleapis.com (Private Google Access)
Fallback: Cloud Shell ──IAP TCP tunnel (35.235.240.0/20)──▶ VM :8181 ──▶ Web preview
```

| Script | Does |
|---|---|
| `install.sh` | creates or completes an install; re-running converges |
| `update.sh` | moves an install to a new release and the newest OS image (data disk kept, snapshotted first); `--os-only` refreshes only the OS |
| `mode.sh` | switches between DRY RUN and live (`--mode=live` together with Obsidio: typed project id + `LIVE`; `--mode=dry-run`: project id, always waits for open windows) |
| `uninstall.sh` | removes an install; keeps the data disk unless `--delete-data` (typed confirmation) |
| `restore.sh` | puts the data disk back to one of the install's snapshots (safety snapshot first, typed confirmation); without `--snapshot` it lists them |
| `status.sh` | read-only: what exists, VM state, image, mode (stored and reported), OS image age and the newest, health, open windows; `--token` prints the setup token |
| `lib.sh` | shared code (names, owner checks, firewall host list, pinned tools, image verify + copy) |
| `cloud-init.yaml` | the VM start-up file (data disk mount, connector env, systemd unit) |
| `tutorial.md` | the Cloud Shell tutorial the "Open in Cloud Shell" button opens |

## Rules the scripts keep

- **Your project only, named explicitly.** No `--project` → the script stops. Every `gcloud`
  call carries `--project=<id>`. You type the project id to confirm before any change.
- **No organisation-level change.** The only project-level change is enabling APIs and the IAP
  service agent. The two service accounts have **no project roles**; the VM's account may only
  read the install's own image registry.
- **Names and ownership.** Every name starts with `--prefix` (default `syncpulse`), so several
  installs can share a project. Every resource carries the owner marker: labels
  `app=syncpulse-connector,install=<prefix>`, or the description `syncpulse-connector
  install=<prefix>` where Google Cloud has no labels (networks, subnets, router, firewall
  policy, address, snapshot schedule, service accounts). Before any change, `install.sh`
  checks every name: a resource with one of its names but **without the marker stops the
  install** with a plain sentence, and nothing is changed. `uninstall.sh` skips such a
  resource. Nothing without the marker is ever adopted, changed or deleted.
- **Images by digest, verified.** `install.sh` / `update.sh` download pinned `cosign` and
  `crane` into a temporary folder (checksums in `lib.sh`), check the release signatures on
  GHCR (`cosign verify`, the release workflow's identity), copy both images into the install's
  Artifact Registry with a digest-preserving copy, check the copied digests are equal, and
  deploy by digest only. A failed check stops before any VM or Cloud Run change. No Cloud
  Build, no build role.
- **DRY RUN unless switched with `mode.sh`.** The mode is the VM metadata key `syncpulse-mode`
  (`dry-run` / `live`); every script that writes the VM's start-up file renders
  `OBSIDIO_DRY_RUN` from it in the same call, and only `live` renders `false` (missing or
  unknown = DRY RUN). A new install writes `dry-run`; `update.sh` and `restore.sh` keep it.
  Going live is done together with Obsidio.
- **Never stop the VM during a window.** `update.sh`, `mode.sh`, `restore.sh` and `uninstall.sh` first ask the
  connector over IAP SSH (`python -m agent.db open-windows`, read-only) whether a window is
  open; they wait (up to `--wait-minutes`, default 75) until none is, or stop. `--force` goes
  ahead with a warning: the restore at the end of an open window is then delayed until the
  connector runs again (for `uninstall.sh`: never, so you restore those campaigns by hand).
  `mode.sh --mode=dry-run` has **no** `--force`: going back to DRY RUN always waits, so every
  open window restores for real.
- `--dry-run` (install) prints every change and makes none.

## What `install.sh` creates

| Resource | Name | Notes |
|---|---|---|
| APIs | | compute, run, iap, artifactregistry, networksecurity, logging, cloudresourcemanager, dns, googleads, displayvideo, doubleclickbidmanager |
| Service accounts | `<p>-vm`, `<p>-proxy` | no project roles |
| VPC + subnets | `<p>-net`; `<p>-vm` `<base>.0.0/28` (Private Google Access), `<p>-proxy` `<base>.1.0/26` | `--cidr-base`, default `10.10` |
| Router + NAT | `<p>-router`, `<p>-nat` | outbound only, VM subnet only |
| Private DNS zones | `<p>-googleapis` (`googleapis.com.`), `<p>-pkg-dev` (`pkg.dev.`) | visible to `<p>-net` only; point every Google API name and the image registry at `private.googleapis.com` (`199.36.153.8/30`, Private Google Access); labelled; removed by `uninstall.sh` |
| Firewall policy | `<p>-fw`, attached to `<p>-net` | rules below |
| Artifact Registry | `<p>-images` | the two image copies |
| Data disk | `<p>-data` (10 GB pd-balanced) | kept by `uninstall.sh` unless `--delete-data` |
| Snapshot schedule | `<p>-daily` | daily 02:00, 7 days, snapshots labelled |
| Internal address | `<p>-vm-ip` = `<base>.0.10` | |
| VM | `<p>-connector` | e2-small, COS (the newest `cos-cloud/cos-stable` image, by name), shielded, `--no-address`, OS Login; metadata `syncpulse-mode=dry-run`, `syncpulse-image`, `syncpulse-os-image` / `-os-date` / `-os-checked`, `cos-update-strategy=update_disabled` |
| Cloud Run | `<p>-ui` | `--iap`, no unauthenticated access, Direct VPC egress `all-traffic`, 0–2 instances |
| IAP access | `roles/iap.httpsResourceAccessor` | for `--allow` (default: you) |

### Firewall policy rules

| Priority | Direction | Rule |
|---|---|---|
| 100 | in | tcp 8181 from the proxy subnet → the VM |
| 110 | in | tcp 22, 8181 from `35.235.240.0/20` (IAP tunnel) → the VM |
| 1000 | out | tcp 443 from the VM → the feed host, `graph.facebook.com`, `business-api.tiktok.com` (FQDN objects) |
| 1010 | out | tcp 443 from the VM → `199.36.153.8/30` (`private.googleapis.com`: every Google API of the allowlist and the image registry, through Private Google Access) |
| 1200 | out | tcp 8181 → the VM's address (the UI proxy) |
| 2000 | out | everything else: **denied and logged** (`--egress-policy=enforce`, the default); allowed and logged with `log`; absent with `off` |

Rules 1000 and 1010 together are the connector's own egress allowlist (`agent/net/egress.py`;
a test keeps `lib.sh` equal to it): its `*.googleapis.com` hosts go through rule 1010, the
others are FQDN objects in rule 1000. All rules log. An install from before this change had a
rule 1100 (the registry by name); a re-run of `install.sh` adds the zones and rule 1010 first,
then deletes rule 1100.

**Why Google goes through Private Google Access.** Google's API names (and
`<region>-docker.pkg.dev`) answer each DNS lookup with one address out of a large, rotating
set. A firewall FQDN rule resolves the name on its own, so the address the VM got is often not
the one the rule holds: measured on a live install, the VM's first image pull went to an
address the registry rule did not match. With the two private zones, every Google name the VM
looks up resolves to the four fixed `private.googleapis.com` addresses, which one IP rule
allows. The zones are visible only to the install's own network; nothing else in the project
changes.

To see the rules as they are in your project (read-only; network firewall policies have no
`rules list` command, so read them from the policy):

```
gcloud compute network-firewall-policies describe <prefix>-fw --global --project=<project> --flatten=rules --format='table(rules.priority,rules.direction,rules.action,rules.match.layer4Configs[].ipProtocol.list():label=PROTO,rules.match.layer4Configs[].ports.flatten():label=PORTS,rules.match.srcIpRanges.list():label=SRC,rules.match.destIpRanges.list():label=DEST_IP,rules.match.destFqdns.list():label=DEST_FQDN,rules.enableLogging:label=LOG)'
```

The four rules at priorities 2147483644–2147483647 (`goto_next`) are Google Cloud's built-in
defaults of every policy; the install's own rules are 100–2000.

**What the network layer can and can't tell apart.** Rule 1010 allows the Private Google
Access block, which serves every Google API: the network layer can't tell one Google API from
another. The exact Google host is enforced by the connector itself (the in-app allowlist checks
every request's host, scheme and port). For the feed host, `graph.facebook.com` and
`business-api.tiktok.com` the network rule is per name (FQDN objects). The
network layer's job is to stop anything that bypasses the application, including the Google
Ads gRPC channel, whose DNS lookups the in-app DNS backstop can't see: whatever it resolves,
it can only connect to addresses the policy allows.

**Cost.** FQDN objects are a Cloud NGFW Standard feature, billed per GB of traffic inspected.
Connector traffic is small: a week of a test install came to $0.00 for inspection, and the
firewall logs to $0.00 (inside Cloud Logging's free allowance). The whole install measured
about $20–21 a month, most of it the VM (~$13.50) and Cloud NAT (~$4.70: its address is
billed per hour).

### Reading the firewall logs

All connections the policy logged in the last day (allowed and denied):

```
gcloud logging read 'logName="projects/<project>/logs/compute.googleapis.com%2Ffirewall" AND jsonPayload.rule_details.reference:"firewallPolicy:<prefix>-fw"' --project=<project> --freshness=1d --format='table(timestamp,jsonPayload.disposition,jsonPayload.connection.dest_ip,jsonPayload.connection.dest_port,jsonPayload.rule_details.priority)'
```

Only the denied ones (expected: none from the connector):

```
gcloud logging read 'logName="projects/<project>/logs/compute.googleapis.com%2Ffirewall" AND jsonPayload.rule_details.reference:"firewallPolicy:<prefix>-fw" AND jsonPayload.disposition="DENIED"' --project=<project> --freshness=1d --format='table(timestamp,jsonPayload.connection.dest_ip,jsonPayload.connection.dest_port)'
```

## Logs

The connector's own log stays **on the VM** (the systemd journal); the VM's service account
has no logging role, and the firewall policy allows no logging endpoint. Read it with:

```
gcloud compute ssh <prefix>-connector --zone=<zone> --tunnel-through-iap --project=<project> --command='sudo journalctl -u syncpulse-connector --no-pager -n 100'
```

The activity log inside the connector (UI → Activity) is the log of record.

## Updates

`update.sh` verifies and copies the new images, waits until no window is open, stops the VM,
snapshots the data disk (`<p>-pre-update-<UTC time>`), points the VM's start-up file at the
new digest, starts it, waits for `/healthz`, then updates the Cloud Run service if its image
changed. Container-Optimized OS re-applies the start-up file on every boot, which is why the
image changes through a restart. A restart signs everyone out of the connector page.

**The operating system.** COS's own automatic updates are off (`cos-update-strategy=
update_disabled`): they reboot at a time of their own choosing, possibly during a window.
`update.sh` refreshes the boot image instead, in the same stop as a release, or alone with
`--os-only`. It lists `cos-stable` images (`gcloud compute images list --filter=family=cos-stable`,
newest first, `cos-cloud` only) and, when the VM's boot disk was made from an older one, after
the window gate, the stop and the data-disk snapshot: creates `<p>-os-<UTC>` from the newest
image by name (labels + `role=os`, pd-balanced, 10 GB) → labels the current boot disk
`role=os` → detaches it → attaches the new one with `--boot` and auto-delete → writes the
start-up file (mode kept, `OBSIDIO_HOST_OS_*` updated) → starts → `/healthz`. Healthy: the
previous boot disk is deleted. Not healthy: it stops the VM, puts the previous boot disk back,
deletes the new one, starts and checks again, then stops with a message. If it stops half-way
(the VM without a boot disk), a re-run attaches the newest unattached `role=os` disk of the
install and carries on. **The one exception to the owner-marker rule:** the VM's first boot
disk (made by `instances create`, named `<p>-connector`) carries no labels; the script labels
it only after reading it as the boot disk of this install's own labelled VM. `--os-only` also
restarts when the image is current, to record the check (`OBSIDIO_HOST_OS_CHECKED_DATE`): the
connector page shows `HOST_OS_OLD` 30 days after the last one. For testing this path,
`install.sh --os-image=<name>` creates the VM from a named older `cos-stable` image of
`cos-cloud` instead of the newest (checked before any change; ignored when the VM exists).
Google deprecates the previous `cos-stable` image as soon as a new one is out, so an older
image is a **deprecated** one: the option accepts a current or deprecated image and refuses an
obsolete or deleted one (list them with `gcloud compute images list --filter=family=cos-stable
--show-deprecated --format='value(name,creationTimestamp,deprecated.state)'`). Google's
project is checked from the image's link, which `gcloud` prints either as a URL or as the bare
project name `cos-cloud`; both are accepted, any other project is refused.

**The mode** (`mode.sh`). Without changing anything it reads the stored mode and asks the
connector (`python -m agent.db mode` over IAP SSH; a connector too old to answer is refused:
update it first). Going live: typed project id, then `LIVE`; `--force` (warned) only in this
direction. Going back: typed project id; always waits. Then: stop → one `add-metadata` with
the start-up file and `syncpulse-mode` → start → `/healthz` → the connector must report the
new `OBSIDIO_DRY_RUN`, and its runtime records the change as a `dry_run_changed` activity row.

**Restoring a snapshot** (for example to go back after an update):

```
./deploy/gcp/restore.sh --project=<project> --prefix=<p>                        # lists the snapshots
./deploy/gcp/restore.sh --project=<project> --prefix=<p> --snapshot=<snapshot>  # restores one
```

It accepts only snapshots carrying the install's labels (the daily ones, `update.sh`'s
`<p>-pre-update-*` and its own `<p>-pre-restore-*`). Order: typed project id and `restore
<snapshot>` → the open-window check (as `update.sh`, `--wait-minutes` / `--force`) → stop the VM
→ safety snapshot `<p>-pre-restore-<UTC>` of the current `<p>-data` (kept) → detach and delete
`<p>-data` → create `<p>-data` from the snapshot (labels, pd-balanced) → attach the `<p>-daily`
schedule → attach it as device `obsidio-data` → start → `/healthz` → `python -m agent.activity
verify` on the VM. The disk keeps its name, so `update.sh` / `uninstall.sh` and the daily
snapshots carry on unchanged. If it stops half-way (for example after the delete), run it
again with the same `--snapshot`: with `<p>-data` missing it creates it from the snapshot and
continues. To undo a restore, restore the safety snapshot it printed.

## Troubleshooting

| You see | Do |
|---|---|
| `STOP: … already exists in project … but was not made by this install` | Another resource has that name. Run again with another `--prefix`. |
| `STOP: billing is off` | Turn billing on for the project (Billing in the console). |
| `NOTE: this project has no Google Cloud organisation` | In the console, open Security → Identity-Aware Proxy once and complete the consent screen it asks for; then open the address. |
| `signature did not verify` / `different digest` | Don't deploy. Contact Obsidio with the version and digests you used. |
| `windows are still open after 75 minutes` | Normal during a busy period: run again later. `--force` only if you accept a delayed restore (never offered for going back to DRY RUN). |
| `did not start the connector, so the VM went back to …` | `update.sh` found the newest OS image unhealthy and put the previous boot disk back. The connector runs as before; tell Obsidio. |
| `a connector older than this script can't report its mode` | Run `update.sh` with the current release first, then `mode.sh`. |
| `could not check the connector's open windows over IAP` | `status.sh` shows whether the VM and connector run. Your account needs IAP-secured Tunnel User and OS Login access (project owners have both). |
| The address gives 400 | Open the address that ends in your project number + `.run.app`; the shorter one Cloud Run also shows is refused by design. |
| The address gives 403 from Google | Your Google account isn't on the IAP access list: Security → Identity-Aware Proxy → the `<p>-ui` service → add the person with the role IAP-secured Web App User. |
| Paths ending in `z` (like `/healthz`) give a Google 404 through the address | Cloud Run reserves them; the scripts check health on the VM instead. |

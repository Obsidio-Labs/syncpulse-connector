#!/usr/bin/env bash
# Shared code for the SyncPulse Connector Google Cloud scripts (install / update / mode /
# restore / uninstall / status). Sourced, never run. Cloud Shell only: gcloud, curl, sha256sum, tar and sed.
#
# Rules kept here (tests/test_deploy_files.py and tests/test_gcp_scripts.py enforce them):
# - every gcloud call goes through gc() / gc_read(), which append --project="$PROJECT";
# - every resource name starts with the prefix; every resource carries the owner marker
#   (labels app=syncpulse-connector,install=<prefix>, or the description "syncpulse-connector
#   install=<prefix>" where Google Cloud has no labels). A resource with the right name but
#   without the marker is never adopted, changed or deleted: the script stops.
# - --dry-run runs only read calls (describe / list) and prints every change instead.

# Variables set here are used by the scripts that source this file.
# shellcheck disable=SC2034
set -euo pipefail
# gcloud never asks a question: a hidden prompt (e.g. "API [dns.googleapis.com] not enabled ...
# enable and retry? (y/N)" behind a 2>/dev/null read) would hang the script.
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

APP_LABEL="syncpulse-connector"
FEED_HOST="feed.obsidiolabs.com"
# The connector's egress allowlist (agent/net/egress.py PLATFORM_HOSTS) + the feed host.
# tests/test_gcp_scripts.py keeps this equal to the Python list; edit both together.
CONNECTOR_FQDNS=(
  "$FEED_HOST"
  googleads.googleapis.com
  oauth2.googleapis.com
  displayvideo.googleapis.com
  doubleclickbidmanager.googleapis.com
  storage.googleapis.com
  graph.facebook.com
  business-api.tiktok.com
)
# Google: Google's API names hand out one rotating address per lookup, so a
# firewall FQDN rule can't follow them (measured live). The VM reaches every Google API and its
# image registry through Private Google Access instead: two private DNS zones on the install's
# network only (googleapis.com, pkg.dev) point at private.googleapis.com, and one IP rule allows
# 443 to it. Rule 1000 keeps FQDNs for the other allowlist hosts. The exact Google host stays
# the in-app allowlist's job.
GOOGLE_VIP_RANGE="199.36.153.8/30"
GOOGLE_VIP_IPS="199.36.153.8,199.36.153.9,199.36.153.10,199.36.153.11"
IAP_TUNNEL_RANGE="35.235.240.0/20"
SOURCE_REGISTRY_DEFAULT="ghcr.io/obsidio-labs"
RELEASE_IDENTITY_PREFIX="https://github.com/Obsidio-Labs/syncpulse-connector/.github/workflows/release.yml@refs/tags/v"
RELEASE_ISSUER="https://token.actions.githubusercontent.com"
COSIGN_VERSION="v3.1.4"
COSIGN_SHA256="424e2c97d0b45fd7a6b608a87f090f35633f4c23ece5f092d48bba11aaf4bbfa"
CRANE_VERSION="v0.22.1"
CRANE_SHA256="0ab7a1d6932a213aed964ce97666c3077fe691c8606413674a8b3e0b9ec4cda0"
# sha256 of the project ids these scripts must never touch (Obsidio's production project).
# Stored as a hash so the id itself never appears under deploy/ (test-enforced).
REFUSED_PROJECT_SHA256="e2c4926067a18efaa0bc9843f8e6edcb4f127175c7d8177455c5fb40746e958e"

# The VM's operating system: Google's Container-Optimized OS, newest image of this family.
# Its automatic updates stay OFF (cos-update-strategy=update_disabled): they reboot at a time
# of their own choosing and could stop the connector during a window. update.sh refreshes the
# boot image instead, after waiting for open windows.
COS_FAMILY="cos-stable"
COS_PROJECT="cos-cloud"

PROJECT=""
REGION="europe-west1"
ZONE=""
PREFIX="syncpulse"
CIDR_BASE="10.10"
DRY_RUN=0
FORCE=0
POLL_SECONDS="${SYNCPULSE_POLL_SECONDS:-60}"
# The VM's settings that live in its metadata and start-up file (written together, always).
MODE="dry-run"; OS_IMAGE=""; OS_IMAGE_DATE=""; OS_CHECKED=""

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
# Today (UTC) and a time stamp for names; fixed by the tests for their golden output only.
today() { if [ -n "${SYNCPULSE_TEST_TODAY:-}" ]; then echo "$SYNCPULSE_TEST_TODAY"; else date -u +%Y-%m-%d; fi; }
stamp() { if [ -n "${SYNCPULSE_TEST_STAMP:-}" ]; then echo "$SYNCPULSE_TEST_STAMP"; else date -u +%Y%m%d%H%M%S; fi; }

# --- gcloud wrappers -------------------------------------------------------------------------
gc_read() { gcloud "$@" --project="$PROJECT"; }
gc() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '+ gcloud'; printf ' %q' "$@"; printf ' --project=%s\n' "$PROJECT"
  else
    gcloud "$@" --project="$PROJECT"
  fi
}

# --- arguments and checks --------------------------------------------------------------------
check_project() {
  [ -n "$PROJECT" ] || die "give the Google Cloud project explicitly: --project=<project id>."
  [[ "$PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "'$PROJECT' is not a project id (lower-case letters, digits and '-'; set it with: export PROJECT=\"your-project-id\")."
  local h
  h="$(printf %s "$PROJECT" | sha256sum | cut -c1-64)"
  [ "$h" != "$REFUSED_PROJECT_SHA256" ] || die "this project must never run the connector install."
}

check_common() {
  check_project
  [[ "$PREFIX" =~ ^[a-z][a-z0-9-]{0,14}[a-z0-9]$ ]] \
    || die "--prefix must be 2-16 characters: lower-case letters, digits and '-'."
  [[ "$REGION" =~ ^[a-z]+-[a-z]+[0-9]$ ]] || die "'$REGION' is not a region."
  [ -n "$ZONE" ] || ZONE="${REGION}-b"
  [[ "$CIDR_BASE" =~ ^(10\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])|192\.168)$ ]] \
    || die "--cidr-base must be the first two parts of a private range, for example 10.10."
  local second="${CIDR_BASE#*.}"
  [ "$second" -le 255 ] || die "--cidr-base '$CIDR_BASE' is not an address."
  names
}

names() {
  NET="${PREFIX}-net"; SUB_VM="${PREFIX}-vm"; SUB_PROXY="${PREFIX}-proxy"
  ROUTER="${PREFIX}-router"; NAT="${PREFIX}-nat"; FW="${PREFIX}-fw"; FW_ASSOC="${PREFIX}-fw-net"
  REPO="${PREFIX}-images"; SA_VM_ID="${PREFIX}-vm"; SA_PROXY_ID="${PREFIX}-proxy"
  SA_VM="${SA_VM_ID}@${PROJECT}.iam.gserviceaccount.com"
  SA_PROXY="${SA_PROXY_ID}@${PROJECT}.iam.gserviceaccount.com"
  DISK="${PREFIX}-data"; SNAP_POLICY="${PREFIX}-daily"; ADDR="${PREFIX}-vm-ip"
  VM="${PREFIX}-connector"; RUN_SVC="${PREFIX}-ui"
  ZONE_APIS="${PREFIX}-googleapis"; ZONE_PKG="${PREFIX}-pkg-dev"
  VM_RANGE="${CIDR_BASE}.0.0/28"; PROXY_RANGE="${CIDR_BASE}.1.0/26"; VM_IP="${CIDR_BASE}.0.10"
  REGISTRY="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}"
  LABELS="app=${APP_LABEL},install=${PREFIX}"
  OS_LABELS="${LABELS},role=os"   # the VM's boot disks (data disk: no role label)
  MARK="${APP_LABEL} install=${PREFIX}"
}

confirm_project() {
  [ "$DRY_RUN" = 1 ] && return 0
  local typed=""
  printf 'Type the project id (%s) to continue: ' "$PROJECT"
  read -r typed || true
  typed="${typed%$'\r'}"  # a Windows-style line end
  [ "$typed" = "$PROJECT" ] || die "the project id was not typed; nothing was changed."
}

# --- ownership -------------------------------------------------------------------------------
# state_of <how> <describe args...>: prints "absent", "ours" or "foreign".
#   how = label (value(labels.install)), runlabel (Cloud Run), desc (value(description)).
state_of() {
  local how="$1"; shift
  local field out
  case "$how" in
    label) field='value(labels.install)' ;;
    runlabel) field='value(metadata.labels.install)' ;;
    desc) field='value(description)' ;;
  esac
  if ! out="$(gc_read "$@" --format="$field" 2>/dev/null)"; then
    echo absent; return
  fi
  case "$how" in
    desc) [ "$out" = "$MARK" ] || [[ "$out" == "$MARK "* ]] && { echo ours; return; } ;;
    *) [ "$out" = "$PREFIX" ] && { echo ours; return; } ;;
  esac
  echo foreign
}

# ensure <what> <how> <describe args...> -- <create args...>
# Creates the resource when absent; stops on a foreign one. Sets ENSURED=created|exists.
ensure() {
  local what="$1" how="$2"; shift 2
  local describe=() create=()
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do describe+=("$1"); shift; done
  shift
  create=("$@")
  case "$(state_of "$how" "${describe[@]}")" in
    ours) say "  ok      $what"; ENSURED=exists ;;
    foreign) die "$what already exists in project $PROJECT but was not made by this install (prefix '$PREFIX'). Choose another --prefix; nothing of it was changed." ;;
    absent) say "  create  $what"; gc "${create[@]}"; ENSURED=created ;;
  esac
}

# owned <how> <describe args...>: 0 when the resource exists and is ours.
owned() { [ "$(state_of "$@")" = ours ]; }

# fw_attachments: the names of the firewall policy's network attachments, one per line (empty
# when the policy is absent). Network firewall policies have no "associations list" command
# (that one is for organisation policies only), so read describe.
fw_attachments() {
  gc_read compute network-firewall-policies describe "$FW" --global \
    --flatten=associations --format='value(associations.name)' 2>/dev/null || true
}

# --- tools (Cloud Shell temp dir, pinned + checksummed) -------------------------------------
TOOLS=""
fetch_tools() {
  if [ "${SYNCPULSE_TEST_TOOLS:-}" = 1 ]; then
    COSIGN=cosign; CRANE=crane; return   # tests only: fakes on PATH, no download
  fi
  TOOLS="$(mktemp -d)"
  curl -fsSLo "$TOOLS/cosign" \
    "https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-amd64"
  echo "${COSIGN_SHA256}  $TOOLS/cosign" | sha256sum -c --quiet \
    || die "the cosign download does not match its published checksum."
  curl -fsSLo "$TOOLS/crane.tgz" \
    "https://github.com/google/go-containerregistry/releases/download/${CRANE_VERSION}/go-containerregistry_Linux_x86_64.tar.gz"
  echo "${CRANE_SHA256}  $TOOLS/crane.tgz" | sha256sum -c --quiet \
    || die "the crane download does not match its published checksum."
  tar -xzf "$TOOLS/crane.tgz" -C "$TOOLS" crane
  chmod +x "$TOOLS/cosign" "$TOOLS/crane"
  COSIGN="$TOOLS/cosign"; CRANE="$TOOLS/crane"
}

# --- images: verify at the source, copy by digest, compare ----------------------------------
VERSION=""; CONNECTOR_DIGEST=""; PROXY_DIGEST=""
SOURCE_REGISTRY="$SOURCE_REGISTRY_DEFAULT"; COSIGN_PUBKEY=""

RELEASE_LINES="paste the three 'Release details for Cloud Shell' lines from the release notes (github.com/Obsidio-Labs/syncpulse-connector/releases), then run this again; nothing was changed"
check_image_args() {
  [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "--version '$VERSION' must look like 1.2.3: $RELEASE_LINES."
  [[ "$CONNECTOR_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || die "--connector-digest must be sha256: and 64 hex characters: $RELEASE_LINES."
  [[ "$PROXY_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || die "--proxy-digest must be sha256: and 64 hex characters: $RELEASE_LINES."
  if [ -n "$COSIGN_PUBKEY" ]; then
    [ -f "$COSIGN_PUBKEY" ] || die "--cosign-pubkey: no file at $COSIGN_PUBKEY."
  fi
}

verify_one() {
  local ref="$1"
  if [ -n "$COSIGN_PUBKEY" ]; then
    # test / gate builds only: a throwaway key, no transparency log
    "$COSIGN" verify --key "$COSIGN_PUBKEY" --insecure-ignore-tlog "$ref" >/dev/null
  else
    "$COSIGN" verify "$ref" \
      --certificate-identity "${RELEASE_IDENTITY_PREFIX}${VERSION}" \
      --certificate-oidc-issuer "$RELEASE_ISSUER" >/dev/null
  fi
}

copy_images() {
  step "Images: verify the signatures, copy by digest into $REGISTRY"
  local src_c="${SOURCE_REGISTRY}/syncpulse-connector@${CONNECTOR_DIGEST}"
  local src_p="${SOURCE_REGISTRY}/syncpulse-connector-ui-proxy@${PROXY_DIGEST}"
  IMAGE_CONNECTOR="${REGISTRY}/syncpulse-connector@${CONNECTOR_DIGEST}"
  IMAGE_PROXY="${REGISTRY}/syncpulse-connector-ui-proxy@${PROXY_DIGEST}"
  if [ "$DRY_RUN" = 1 ]; then
    say "+ cosign verify $src_c"; say "+ cosign verify $src_p"
    say "+ crane copy $src_c ${REGISTRY}/syncpulse-connector:${VERSION}"
    say "+ crane copy $src_p ${REGISTRY}/syncpulse-connector-ui-proxy:${VERSION}"
    return
  fi
  fetch_tools
  gc_read auth print-access-token \
    | "$CRANE" auth login "${REGION}-docker.pkg.dev" -u oauth2accesstoken --password-stdin >/dev/null
  verify_one "$src_c" || die "the connector image signature did not verify. Don't deploy it; contact Obsidio."
  verify_one "$src_p" || die "the UI proxy image signature did not verify. Don't deploy it; contact Obsidio."
  say "  signatures verified"
  "$CRANE" copy "$src_c" "${REGISTRY}/syncpulse-connector:${VERSION}" >/dev/null
  "$CRANE" copy "$src_p" "${REGISTRY}/syncpulse-connector-ui-proxy:${VERSION}" >/dev/null
  [ "$("$CRANE" digest "${REGISTRY}/syncpulse-connector:${VERSION}")" = "$CONNECTOR_DIGEST" ] \
    || die "the copied connector image has a different digest; nothing was deployed."
  [ "$("$CRANE" digest "${REGISTRY}/syncpulse-connector-ui-proxy:${VERSION}")" = "$PROXY_DIGEST" ] \
    || die "the copied UI proxy image has a different digest; nothing was deployed."
  say "  copied; digests equal"
}

# --- VM start-up file ------------------------------------------------------------------------
public_url() { echo "https://${RUN_SVC}-${PROJECT_NUMBER}.${REGION}.run.app"; }

# DRY RUN unless the stored mode is exactly "live" (a missing or unknown value is DRY RUN).
dry_run_value() { if [ "$MODE" = live ]; then echo false; else echo true; fi; }
mode_label() { if [ "$1" = live ]; then echo "LIVE"; else echo "DRY RUN"; fi; }

render_cloud_init() {
  local out="$1" here
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  sed -e "s#__PUBLIC_URL__#$(public_url)#" \
      -e "s#__PROXY_RANGE__#${PROXY_RANGE}#" \
      -e "s#__REGISTRY_HOST__#${REGION}-docker.pkg.dev#" \
      -e "s#__IMAGE__#${IMAGE_CONNECTOR}#" \
      -e "s#__DRY_RUN__#$(dry_run_value)#" \
      -e "s#__OS_IMAGE__#${OS_IMAGE:-unknown}#" \
      -e "s#__OS_IMAGE_DATE__#${OS_IMAGE_DATE:-unknown}#" \
      -e "s#__OS_CHECKED_DATE__#${OS_CHECKED:-unknown}#" \
      "$here/cloud-init.yaml" > "$out"
}

# The VM metadata written with every start-up file: the connector image, the mode and the OS
# record (read back by update.sh / mode.sh / status.sh), and COS automatic updates off.
vm_metadata() {
  printf 'syncpulse-image=%s,syncpulse-mode=%s,syncpulse-os-image=%s,syncpulse-os-date=%s,syncpulse-os-checked=%s,cos-update-strategy=update_disabled' \
    "$IMAGE_CONNECTOR" "$MODE" "${OS_IMAGE:-unknown}" "${OS_IMAGE_DATE:-unknown}" "${OS_CHECKED:-unknown}"
}

# write_vm_config: render the start-up file and store it with the metadata in ONE call, so the
# mode in the file and in syncpulse-mode can't differ. COS applies it at the next boot.
write_vm_config() {
  local f
  f="$(mktemp)"
  render_cloud_init "$f"
  say "  update  VM $VM settings (mode $(mode_label "$MODE"), connector ${IMAGE_CONNECTOR##*@}, OS ${OS_IMAGE:-unknown})"
  gc compute instances add-metadata "$VM" --zone="$ZONE" \
    --metadata-from-file="user-data=$f" --metadata="$(vm_metadata)"
  rm -f "$f"
}

vm_meta() {
  gc_read compute instances describe "$VM" --zone="$ZONE" \
    --format="value(metadata.items.$1)" 2>/dev/null || true
}
vm_image() { vm_meta syncpulse-image; }
vm_mode() { if [ "$(vm_meta syncpulse-mode)" = live ]; then echo live; else echo dry-run; fi; }
load_vm_os() {
  OS_IMAGE="$(vm_meta syncpulse-os-image)"
  OS_IMAGE_DATE="$(vm_meta syncpulse-os-date)"
  OS_CHECKED="$(vm_meta syncpulse-os-checked)"
}

# --- the operating system (boot image) ------------------------------------------------------
# Real gcloud (Cloud Shell, 2026-12) prints an image's selfLink in value(...) as the bare project
# ("cos-cloud"), not as the URL the API returns. Both shapes are accepted; any other project is
# refused. Resource links in other reads are compared the same way (link_is below).

# image_from_cos <image name> <selfLink as printed>: 0 when the image is Google's (cos-cloud).
image_from_cos() {
  [ "$2" = "$COS_PROJECT" ] || [[ "$2" == */projects/"$COS_PROJECT"/global/images/"$1" ]]
}

# link_is <link as printed> <name> [<URL path before the name>]: a resource link printed by
# value(...) is the bare name, or a URL ending in "<path>/<name>" (path checked when given).
link_is() {
  case "$1" in
    */*) [ "${1##*/}" = "$2" ] && { [ -z "${3:-}" ] || [[ "$1" == *"$3/$2" ]]; } ;;
    *) [ "$1" = "$2" ] ;;
  esac
}

# list_has <list as printed> <name>: value(...) joins a list with ';' (',' accepted too).
list_has() {
  local item
  for item in $(printf '%s' "$1" | tr ';,' '  '); do
    link_is "$item" "$2" && return 0
  done
  return 1
}

# latest_os: the newest current image of the family in Google's image project ->
# LATEST_OS_IMAGE and LATEST_OS_DATE (its publish day). Deprecated images are not listed.
latest_os() {
  local name created link
  LATEST_OS_IMAGE=""; LATEST_OS_DATE=""
  while IFS=$'\t' read -r name created link; do
    if [ -n "$name" ] && image_from_cos "$name" "$link"; then
      LATEST_OS_IMAGE="$name"; LATEST_OS_DATE="${created:0:10}"; break
    fi
  done < <(gc_read compute images list --filter="family=$COS_FAMILY" \
    --sort-by=~creationTimestamp --format='value(name,creationTimestamp,selfLink)' 2>/dev/null \
    | tr -d '\r' || true)
  [ -n "$LATEST_OS_IMAGE" ] || die "could not find the newest $COS_FAMILY image of $COS_PROJECT (compute images list); nothing was changed."
}

# pinned_os <image name>: an image chosen with install.sh --os-image. It must be an image of the
# family in Google's image project that new machines may still use: current or DEPRECATED
# (Google deprecates the previous cos-stable image as soon as a new one is out, so an older
# image is always deprecated), never OBSOLETE or DELETED -> PINNED_OS_DATE, PINNED_OS_STATE.
pinned_os() {
  local line
  line="$(gc_read compute images list --filter="name=$1" --show-deprecated \
    --format='value(name,creationTimestamp,selfLink,family,deprecated.state)' 2>/dev/null \
    | awk -F'\t' -v n="$1" '$1 == n { print; exit }' || true)"
  [ -n "$line" ] || die "--os-image $1: no such image (compute images list --show-deprecated). Pick one from 'gcloud compute images list --filter=family=$COS_FAMILY --show-deprecated'; nothing was changed."
  { image_from_cos "$1" "$(printf '%s' "$line" | cut -f3)" \
      && [ "$(printf '%s' "$line" | cut -f4)" = "$COS_FAMILY" ]; } \
    || die "--os-image $1 is not a $COS_FAMILY image of $COS_PROJECT; nothing was changed."
  PINNED_OS_STATE="$(printf '%s' "$line" | cut -f5)"
  case "$PINNED_OS_STATE" in
    ""|ACTIVE) PINNED_OS_STATE=current ;;
    DEPRECATED) PINNED_OS_STATE=deprecated ;;
    *) die "--os-image $1 is $PINNED_OS_STATE: Google no longer lets new machines use it. Pick the newest DEPRECATED image instead; nothing was changed." ;;
  esac
  PINNED_OS_DATE="$(printf '%s' "$line" | cut -f2 | cut -c1-10)"
}

# image_date <image name>: Google's publish day of an image (deprecated ones included).
image_date() {
  gc_read compute images list --filter="name=$1" --show-deprecated \
    --format='value(creationTimestamp)' 2>/dev/null | head -n1 | cut -c1-10 || true
}

# boot_disk: the name of the VM's boot disk (empty if none is attached).
boot_disk() {
  gc_read compute instances describe "$VM" --zone="$ZONE" --flatten=disks \
    --format='value(disks.boot,disks.source.basename())' 2>/dev/null \
    | awk -F'\t' '$1 == "True" { print $2; exit }' || true
}

disk_image() {
  gc_read compute disks describe "$1" --zone="$ZONE" \
    --format='value(sourceImage.basename())' 2>/dev/null || true
}

# spare_os_disks: this install's boot disks attached to no VM, newest first (left by an
# update.sh that stopped half-way through the boot-disk swap).
spare_os_disks() {
  gc_read compute disks list --filter="labels.app=$APP_LABEL AND labels.install=$PREFIX AND labels.role=os AND -users:*" \
    --sort-by=~creationTimestamp --format='value(name)' 2>/dev/null || true
}

days_since() {  # days_since <YYYY-MM-DD>: whole days until today (empty if not a date)
  local t0 t1
  t0="$(date -u -d "$1" +%s 2>/dev/null)" || return 0
  t1="$(date -u -d "$(today)" +%s)"
  echo $(( (t1 - t0) / 86400 ))
}

# --- talking to the connector on the VM (IAP SSH) -------------------------------------------
vm_ssh() { gc_read compute ssh "$VM" --zone="$ZONE" --tunnel-through-iap --quiet --command="$1"; }

vm_running() {
  [ "$(gc_read compute instances describe "$VM" --zone="$ZONE" --format='value(status)' 2>/dev/null || true)" = RUNNING ]
}

# window_gate <action words> [noforce]: never stop the VM while a window is open.
# Waits up to WAIT_MINUTES for the open windows to end; refuses unless --force.
# With "noforce" (mode.sh going back to DRY RUN) --force is never offered or honoured.
WAIT_MINUTES=75
window_gate() {
  local action="$1" force="$FORCE" hint report open next pending waited=0
  hint=", or pass --force to $action anyway"
  if [ "${2:-}" = noforce ]; then force=0; hint=""; fi
  if ! vm_running; then say "  the VM is not running: no window can be open"; return 0; fi
  if [ "$DRY_RUN" = 1 ]; then
    say "+ (check open windows on $VM over IAP; wait up to $WAIT_MINUTES min)"; return 0
  fi
  while :; do
    if ! report="$(vm_ssh 'sudo docker exec syncpulse-connector python -m agent.db open-windows --store-dir /data/store' 2>/dev/null)"; then
      if [ "$force" = 1 ]; then
        say "WARNING: could not check the connector's open windows; continuing because of --force."
        return 0
      fi
      die "could not check the connector's open windows over IAP, so it was not stopped. Check that the VM and the connector are running (status.sh)${hint}."
    fi
    open="$(printf '%s\n' "$report" | sed -n 's/^open_windows=//p')"
    next="$(printf '%s\n' "$report" | sed -n 's/^next_ends_at=//p')"
    pending="$(printf '%s\n' "$report" | sed -n 's/^restores_pending=//p')"
    [ -n "$open" ] || die "the connector's window check gave no answer; nothing was stopped."
    if [ "${pending:-0}" != 0 ]; then
      say "  note: $pending restore(s) are failing and being retried; they continue after the restart."
    fi
    if [ "$open" = 0 ]; then say "  no window is open"; return 0; fi
    if [ "$force" = 1 ]; then
      say "WARNING: $open window(s) are open (next ends at $next UTC). Because of --force the"
      say "connector stops now: the restore at the end of each open window (pausing the triggered"
      say "campaigns, re-enabling the untriggered ones) is delayed until the connector runs again."
      return 0
    fi
    if [ "$waited" -ge "$WAIT_MINUTES" ]; then
      if [ -n "$hint" ]; then hint="$hint (an in-progress restore is then delayed)"; fi
      die "$open window(s) are still open after $WAIT_MINUTES minutes (next ends at $next UTC); nothing was stopped. Run again later${hint}."
    fi
    say "  $open window(s) open, next ends at $next UTC; waiting (checked every minute, up to $WAIT_MINUTES min)"
    sleep "$POLL_SECONDS"
    waited=$((waited + 1))
  done
}

# healthy_within: 0 once /healthz answers ok / setup (10 s per try, 5 minutes), else 1.
healthy_within() {
  [ "$DRY_RUN" = 1 ] && { say "+ (wait for /healthz on $VM over IAP)"; return 0; }
  local _ out
  for _ in $(seq 1 30); do
    out="$(vm_ssh 'curl -s http://localhost:8181/healthz' 2>/dev/null || true)"
    case "$out" in *'"ok"'*|*'"setup"'*) say "  healthy: $out"; return 0 ;; esac
    sleep "$((POLL_SECONDS / 6))"
  done
  return 1
}

wait_healthy() {
  healthy_within \
    || die "the connector did not report healthy within 5 minutes. Look at: status.sh --project=$PROJECT --prefix=$PREFIX"
}

# connector_mode: the connector's own report (python -m agent.db mode), "key=value" lines.
connector_mode() {
  vm_ssh 'sudo docker exec syncpulse-connector python -m agent.db mode --store-dir /data/store'
}

#!/usr/bin/env bash
# Show the state of a SyncPulse Connector install (read-only: changes nothing).
#
#   ./deploy/gcp/status.sh --project=<id> [--region=europe-west1] [--zone=<region>-b] \
#     [--prefix=syncpulse] [--token]
#
# --token also prints the one-time setup token while the admin password is not set yet.

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$HERE/lib.sh"

SHOW_TOKEN=0
usage() { sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ "$#" -gt 0 ]; do
  arg="$1"; val=""
  if [[ "$arg" == --*=* ]]; then val="${arg#*=}"; arg="${arg%%=*}"
  elif [ "$#" -gt 1 ] && [[ "$2" != --* ]]; then val="$2"; shift; fi
  case "$arg" in
    --project) PROJECT="$val" ;;
    --region) REGION="$val" ;;
    --zone) ZONE="$val" ;;
    --prefix) PREFIX="$val" ;;
    --token) SHOW_TOKEN=1 ;;
    -h|--help) usage 0 ;;
    *) die "unknown option '$arg' (see --help)." ;;
  esac
  shift
done
check_common
PROJECT_NUMBER="$(gc_read projects describe "$PROJECT" --format='value(projectNumber)' 2>/dev/null)" \
  || die "project $PROJECT was not found, or your account can't see it."

row() { printf '  %-8s %s\n' "$1" "$2"; }
step "Install '$PREFIX' in $PROJECT"
row "$(state_of desc compute networks describe "$NET")" "network $NET"
row "$(state_of desc compute network-firewall-policies describe "$FW" --global)" "firewall policy $FW"
row "$(state_of label dns managed-zones describe "$ZONE_APIS")" "DNS zone $ZONE_APIS (googleapis.com -> Private Google Access)"
row "$(state_of label dns managed-zones describe "$ZONE_PKG")" "DNS zone $ZONE_PKG (pkg.dev -> Private Google Access)"
row "$(state_of label artifacts repositories describe "$REPO" --location="$REGION")" "registry $REPO"
row "$(state_of label compute disks describe "$DISK" --zone="$ZONE")" "disk $DISK"
row "$(state_of label compute instances describe "$VM" --zone="$ZONE")" "VM $VM"
row "$(state_of runlabel run services describe "$RUN_SVC" --region="$REGION")" "Cloud Run $RUN_SVC"
EGRESS="$(gc_read compute network-firewall-policies rules describe 2000 --firewall-policy="$FW" \
  --global-firewall-policy --format='value(action)' 2>/dev/null || echo none)"
say "  egress rule 2000: $EGRESS (deny = enforce, allow = measuring, none = off)"

if owned label compute instances describe "$VM" --zone="$ZONE"; then
  step "Connector"
  say "  VM status: $(gc_read compute instances describe "$VM" --zone="$ZONE" --format='value(status)')"
  say "  image:     $(vm_image)"
  STORED="$(vm_mode)"
  say "  mode:      $(mode_label "$STORED") (stored on the VM; mode.sh changes it)"

  step "Operating system"
  BOOT="$(boot_disk)"
  CURRENT_OS="$(disk_image "$BOOT")"
  OS_DATE="$(image_date "$CURRENT_OS")"
  say "  boot image: ${CURRENT_OS:-unknown} (published ${OS_DATE:-?}, $(days_since "$OS_DATE") days ago)"
  latest_os
  say "  newest:     $LATEST_OS_IMAGE (published $LATEST_OS_DATE)"
  CHECKED="$(vm_meta syncpulse-os-checked)"
  AGE="$(days_since "$CHECKED")"
  say "  last updated or checked by update.sh: ${CHECKED:-never} ${AGE:+($AGE days ago)}"
  if [ "$CURRENT_OS" != "$LATEST_OS_IMAGE" ] || [ -z "$AGE" ] || [ "$AGE" -gt 30 ]; then
    say "  -> run: ./deploy/gcp/update.sh --project=$PROJECT --prefix=$PREFIX --os-only"
  fi
  say "  automatic OS updates: $(vm_meta cos-update-strategy | sed 's/^$/not set/') (update_disabled = off, on purpose)"

  if vm_running; then
    step "Connector, live"
    say "  health:    $(vm_ssh 'curl -s http://localhost:8181/healthz' 2>/dev/null || echo 'no answer')"
    if REPORT="$(connector_mode 2>/dev/null)"; then
      CONF="$(sed -n 's/^dry_run_configured=//p' <<< "$REPORT")"
      say "  reports:   DRY_RUN=$CONF; runtime in this mode since $(sed -n 's/^recorded_at=//p' <<< "$REPORT")"
      MODE="$STORED"
      if [ "$CONF" != "$(dry_run_value)" ]; then
        say "  MISMATCH:  the stored mode is $(mode_label "$STORED"), the connector runs with DRY_RUN=$CONF."
        say "             It applies the stored mode at its next start; tell Obsidio."
      fi
    else
      say "  reports:   mode not available (connector not running, or older than this script)"
    fi
    vm_ssh 'sudo docker exec syncpulse-connector python -m agent.db open-windows --store-dir /data/store' 2>/dev/null \
      | sed 's/^/  /' || say "  windows:   could not check"
    if [ "$SHOW_TOKEN" = 1 ]; then
      say "  setup token: $(vm_ssh "sudo sh -c 'cat /mnt/disks/syncpulse/data/store/setup_token 2>/dev/null || echo none (already used)'" 2>/dev/null)"
    fi
  fi
  say "  address:   $(public_url)"
fi

#!/usr/bin/env bash
# Put the connector's data disk back to a snapshot, from Cloud Shell.
#
#   ./deploy/gcp/restore.sh --project=<id> [--prefix=syncpulse] --snapshot=<name> \
#     [--region=europe-west1] [--zone=<region>-b] [--wait-minutes=75] [--force] [--dry-run]
#
# Without --snapshot it lists the install's snapshots (newest first) and changes nothing.
# Order: wait until no window is open -> stop the VM -> a safety snapshot of the current disk
# (<prefix>-pre-restore-<UTC>, kept) -> replace <prefix>-data with a disk made from the chosen
# snapshot (same name, labels, daily schedule, device name obsidio-data) -> start -> health
# check -> activity log check. Only snapshots of this install (its labels) are accepted. If it
# stops half-way, run it again with the same --snapshot: it carries on where it stopped.

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$HERE/lib.sh"

SNAPSHOT=""
usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ "$#" -gt 0 ]; do
  arg="$1"; val=""
  if [[ "$arg" == --*=* ]]; then val="${arg#*=}"; arg="${arg%%=*}"
  elif [ "$#" -gt 1 ] && [[ "$2" != --* ]]; then val="$2"; shift; fi
  case "$arg" in
    --project) PROJECT="$val" ;;
    --region) REGION="$val" ;;
    --zone) ZONE="$val" ;;
    --prefix) PREFIX="$val" ;;
    --snapshot) SNAPSHOT="$val" ;;
    --wait-minutes) WAIT_MINUTES="$val" ;;
    --force) FORCE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage 0 ;;
    *) die "unknown option '$arg' (see --help)." ;;
  esac
  shift
done

check_common
[[ "$WAIT_MINUTES" =~ ^[0-9]+$ ]] || die "--wait-minutes must be a number."
gc_read projects describe "$PROJECT" --format='value(projectNumber)' >/dev/null 2>&1 \
  || die "project $PROJECT was not found, or your account can't see it."

if [ -z "$SNAPSHOT" ]; then
  step "Snapshots of install '$PREFIX' (newest first)"
  gc_read compute snapshots list --filter="labels.app=$APP_LABEL AND labels.install=$PREFIX" \
    --sort-by=~creationTimestamp --format='value(name)' | sed 's/^/  /'
  say "Choose one and run again with --snapshot=<name>. Nothing was changed."
  exit 0
fi

step "Restore $DISK of install '$PREFIX' from snapshot $SNAPSHOT"
owned label compute snapshots describe "$SNAPSHOT" \
  || die "snapshot $SNAPSHOT does not exist or was not made by this install (prefix '$PREFIX'). Run without --snapshot to list them."
owned label compute instances describe "$VM" --zone="$ZONE" \
  || die "no install with prefix '$PREFIX' in $PROJECT (VM $VM). Check --prefix / --zone."
DISK_STATE="$(state_of label compute disks describe "$DISK" --zone="$ZONE")"
[ "$DISK_STATE" != foreign ] || die "disk $DISK was not made by this install; nothing was changed."
confirm_project
if [ "$DRY_RUN" != 1 ]; then
  say "The connector's current data (activity log, mapping, credentials, metrics) is replaced by the"
  say "snapshot's. A safety snapshot of the current disk is taken first and kept."
  printf 'Type "restore %s" to confirm: ' "$SNAPSHOT"
  read -r typed || true
  typed="${typed%$'\r'}"  # a Windows-style line end
  [ "$typed" = "restore $SNAPSHOT" ] || die "not confirmed; nothing was changed."
fi

attached() {
  gc_read compute instances describe "$VM" --zone="$ZONE" --flatten=disks \
    --format='value(disks.deviceName)' 2>/dev/null | grep -qx obsidio-data
}

step "Stop the connector"
window_gate "restore"
if vm_running; then
  say "  stop    VM $VM"
  gc compute instances stop "$VM" --zone="$ZONE"
else
  say "  ok      VM $VM is stopped"
fi

step "Replace the data disk"
if [ "$DISK_STATE" = ours ]; then
  SAFETY="${PREFIX}-pre-restore-$(stamp)"
  say "  create  safety snapshot $SAFETY of the current $DISK (kept)"
  gc compute disks snapshot "$DISK" --zone="$ZONE" --snapshot-names="$SAFETY" --labels="$LABELS"
  if attached; then
    say "  detach  $DISK from $VM"
    gc compute instances detach-disk "$VM" --disk="$DISK" --zone="$ZONE"
  fi
  say "  delete  the old $DISK (its data is in $SAFETY)"
  gc compute disks delete "$DISK" --zone="$ZONE" --quiet
else
  say "  note    $DISK is missing (an earlier restore stopped half-way); making it from the snapshot"
fi
say "  create  $DISK from $SNAPSHOT"
gc compute disks create "$DISK" --zone="$ZONE" --source-snapshot="$SNAPSHOT" --type=pd-balanced \
  --labels="$LABELS"
say "  attach  the daily snapshot schedule $SNAP_POLICY"
gc compute disks add-resource-policies "$DISK" --resource-policies="$SNAP_POLICY" --zone="$ZONE"
say "  attach  $DISK to $VM as obsidio-data"
gc compute instances attach-disk "$VM" --disk="$DISK" --device-name=obsidio-data --mode=rw --zone="$ZONE"

step "Start the connector"
say "  start   VM $VM"
gc compute instances start "$VM" --zone="$ZONE"
wait_healthy
if [ "$DRY_RUN" != 1 ]; then
  CHAIN="$(vm_ssh 'sudo docker exec syncpulse-connector python -m agent.activity verify --store-dir /data/store' 2>&1 || true)"
  say "  activity log check: $(printf '%s' "$CHAIN" | tail -1)"
fi

step "Done"
say "The connector runs on the data of $SNAPSHOT. Open windows of that time that have ended since"
say "were closed at start-up (their campaigns were put back to the baseline)."
if [ "$DISK_STATE" = ours ]; then
  say "Safety snapshot of the replaced data: $SAFETY. To go back to it:"
  say "  ./deploy/gcp/restore.sh --project=$PROJECT --prefix=$PREFIX --snapshot=$SAFETY"
fi
say "A restart signs everyone out of the connector page; sign in again."

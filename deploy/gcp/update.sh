#!/usr/bin/env bash
# Move an installed SyncPulse Connector to a new release and/or refresh its operating system,
# from Cloud Shell. No data is lost: the data disk is kept, and snapshotted first.
#
#   ./deploy/gcp/update.sh --project=<id> --version=<x.y.z> \
#     --connector-digest=sha256:<..> --proxy-digest=sha256:<..> \
#     [--region=europe-west1] [--zone=<region>-b] [--prefix=syncpulse] \
#     [--wait-minutes=75] [--force] [--dry-run]
#   ./deploy/gcp/update.sh --project=<id> --os-only [--prefix=syncpulse] [...same options]
#
# Order: verify + copy the new images -> find the newest Container-Optimized OS image -> wait
# until no window is open -> stop the VM -> snapshot the data disk -> a new boot disk from the
# newest OS image, if there is one -> point the VM at the new digest -> start -> health check
# (a new OS image that fails it is swapped back) -> the UI proxy (only if its image changed).
# --os-only keeps the release and refreshes only the OS; it restarts even when the OS is
# current, to record the check (the connector page asks for one 30 days after the last).
# The mode (DRY RUN or live) is kept. The VM is never stopped while a window is open, unless
# --force (an in-progress restore is then delayed until the connector runs again).

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$HERE/lib.sh"

OS_ONLY=0
usage() { sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ "$#" -gt 0 ]; do
  arg="$1"; val=""
  if [[ "$arg" == --*=* ]]; then val="${arg#*=}"; arg="${arg%%=*}"
  elif [ "$#" -gt 1 ] && [[ "$2" != --* ]]; then val="$2"; shift; fi
  case "$arg" in
    --project) PROJECT="$val" ;;
    --region) REGION="$val" ;;
    --zone) ZONE="$val" ;;
    --prefix) PREFIX="$val" ;;
    --version) VERSION="$val" ;;
    --connector-digest) CONNECTOR_DIGEST="$val" ;;
    --proxy-digest) PROXY_DIGEST="$val" ;;
    --source-registry) SOURCE_REGISTRY="$val" ;;
    --cosign-pubkey) COSIGN_PUBKEY="$val" ;;
    --os-only) OS_ONLY=1 ;;
    --wait-minutes) WAIT_MINUTES="$val" ;;
    --force) FORCE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage 0 ;;
    *) die "unknown option '$arg' (see --help)." ;;
  esac
  shift
done

check_common
if [ "$OS_ONLY" = 1 ]; then
  [ -z "$VERSION$CONNECTOR_DIGEST$PROXY_DIGEST" ] \
    || die "--os-only keeps the running release: give no --version or digests with it."
else
  check_image_args
fi
[[ "$WAIT_MINUTES" =~ ^[0-9]+$ ]] || die "--wait-minutes must be a number."

if [ "$OS_ONLY" = 1 ]; then
  step "Refresh the operating system of $PREFIX in $PROJECT"
else
  step "Update $PREFIX in $PROJECT to $VERSION"
fi
PROJECT_NUMBER="$(gc_read projects describe "$PROJECT" --format='value(projectNumber)' 2>/dev/null)" \
  || die "project $PROJECT was not found, or your account can't see it."
owned label compute instances describe "$VM" --zone="$ZONE" \
  || die "no install with prefix '$PREFIX' in $PROJECT (VM $VM). Check --prefix / --zone, or run install.sh."
PROXY_RANGE="$(gc_read compute networks subnets describe "$SUB_PROXY" --region="$REGION" --format='value(ipCidrRange)')"
confirm_project

CURRENT_VM="$(vm_image)"
CURRENT_PROXY="$(gc_read run services describe "$RUN_SVC" --region="$REGION" \
  --format='value(spec.template.spec.containers[0].image)' 2>/dev/null || true)"
if [ "$OS_ONLY" = 1 ]; then
  [ -n "$CURRENT_VM" ] || die "VM $VM has no record of its connector image; run update.sh with the release details instead."
  IMAGE_CONNECTOR="$CURRENT_VM"; IMAGE_PROXY="$CURRENT_PROXY"
else
  copy_images
fi
MODE="$(vm_mode)"            # kept: only mode.sh changes it
load_vm_os
PREV_CHECKED="$OS_CHECKED"

step "Operating system ($COS_PROJECT/$COS_FAMILY)"
latest_os
BOOT="$(boot_disk)"
if [ -z "$BOOT" ]; then
  # An earlier update stopped half-way through the boot-disk swap: put the newest of this
  # install's OS disks back (it is labelled role=os before anything is detached).
  SPARE="$(spare_os_disks | head -n1)"
  [ -n "$SPARE" ] || die "VM $VM has no boot disk, and no spare OS disk of this install was found. Nothing was changed; contact Obsidio."
  say "  attach  $SPARE as the boot disk (an earlier update stopped half-way)"
  gc compute instances attach-disk "$VM" --disk="$SPARE" --boot --zone="$ZONE"
  gc compute instances set-disk-auto-delete "$VM" --disk="$SPARE" --auto-delete --zone="$ZONE"
  BOOT="$SPARE"
fi
CURRENT_OS="$(disk_image "$BOOT")"
say "  running $CURRENT_OS (boot disk $BOOT)"
say "  newest  $LATEST_OS_IMAGE (published $LATEST_OS_DATE)"
NEED_OS=0
if [ "$CURRENT_OS" = "$LATEST_OS_IMAGE" ]; then
  say "  ok      the operating system is current"
else
  NEED_OS=1
  say "  -> a new boot disk from $LATEST_OS_IMAGE"
fi
NEED_VM=0
[ "$CURRENT_VM" = "$IMAGE_CONNECTOR" ] || NEED_VM=1

if [ "$OS_ONLY" != 1 ] && [ "$NEED_VM" = 0 ] && [ "$NEED_OS" = 0 ] && [ "$CURRENT_PROXY" = "$IMAGE_PROXY" ]; then
  say "Already on $VERSION with the newest operating system; nothing to change."
  say "(update.sh --project=$PROJECT --prefix=$PREFIX --os-only restarts it to record the OS check.)"
  exit 0
fi

# swap_boot <old> <new>: stopped VM only. The old disk is labelled as this install's first
# (the boot disk "instances create" made carries no labels: the one documented exception to
# the owner-marker rule, identified as the boot disk of this install's own labelled VM).
swap_boot() {
  local old="$1" new="$2"
  say "  label   $old (role=os) so a later run can find it"
  gc compute disks add-labels "$old" --labels="$OS_LABELS" --zone="$ZONE"
  say "  detach  boot disk $old"
  gc compute instances detach-disk "$VM" --disk="$old" --zone="$ZONE"
  say "  attach  $new as the boot disk"
  gc compute instances attach-disk "$VM" --disk="$new" --boot --zone="$ZONE"
  gc compute instances set-disk-auto-delete "$VM" --disk="$new" --auto-delete --zone="$ZONE"
}

if [ "$NEED_VM" = 1 ] || [ "$NEED_OS" = 1 ] || [ "$OS_ONLY" = 1 ]; then
  step "Connector: wait for open windows, then restart"
  window_gate "update"
  if vm_running; then
    say "  stop    VM $VM"
    gc compute instances stop "$VM" --zone="$ZONE"
  fi
  SNAP="${PREFIX}-pre-update-$(stamp)"
  say "  create  snapshot $SNAP of $DISK"
  gc compute disks snapshot "$DISK" --zone="$ZONE" --snapshot-names="$SNAP" --labels="$LABELS"
  NEW_BOOT=""
  if [ "$NEED_OS" = 1 ]; then
    NEW_BOOT="${PREFIX}-os-$(stamp)"
    say "  create  boot disk $NEW_BOOT from $LATEST_OS_IMAGE"
    gc compute disks create "$NEW_BOOT" --zone="$ZONE" --image="$LATEST_OS_IMAGE" \
      --image-project="$COS_PROJECT" --size=10GB --type=pd-balanced --labels="$OS_LABELS"
    swap_boot "$BOOT" "$NEW_BOOT"
    OS_IMAGE="$LATEST_OS_IMAGE"; OS_IMAGE_DATE="$LATEST_OS_DATE"
  else
    OS_IMAGE="$CURRENT_OS"; OS_IMAGE_DATE="$(image_date "$CURRENT_OS")"
  fi
  OS_CHECKED="$(today)"
  write_vm_config
  say "  start   VM $VM"
  gc compute instances start "$VM" --zone="$ZONE"
  if ! healthy_within; then
    [ "$NEED_OS" = 1 ] \
      || die "the connector did not report healthy within 5 minutes. Look at: status.sh --project=$PROJECT --prefix=$PREFIX"
    say "The connector did not become healthy on $LATEST_OS_IMAGE: going back to $CURRENT_OS."
    say "  stop    VM $VM"
    gc compute instances stop "$VM" --zone="$ZONE"
    swap_boot "$NEW_BOOT" "$BOOT"
    say "  delete  boot disk $NEW_BOOT"
    gc compute disks delete "$NEW_BOOT" --zone="$ZONE" --quiet
    OS_IMAGE="$CURRENT_OS"; OS_IMAGE_DATE="$(image_date "$CURRENT_OS")"; OS_CHECKED="$PREV_CHECKED"
    write_vm_config
    say "  start   VM $VM"
    gc compute instances start "$VM" --zone="$ZONE"
    wait_healthy
    die "the newest OS image $LATEST_OS_IMAGE did not start the connector, so the VM went back to $CURRENT_OS, where it is healthy again. Tell Obsidio; nothing else is needed now."
  fi
  if [ "$NEED_OS" = 1 ]; then
    say "  delete  the previous boot disk $BOOT (the VM runs on $NEW_BOOT)"
    gc compute disks delete "$BOOT" --zone="$ZONE" --quiet
  fi
else
  say "  ok      the connector already runs this image"
fi

if [ "$CURRENT_PROXY" != "$IMAGE_PROXY" ]; then
  step "UI proxy"
  say "  update  Cloud Run service $RUN_SVC"
  gc run deploy "$RUN_SVC" --image="$IMAGE_PROXY" --region="$REGION"
fi

step "Done"
if [ "$DRY_RUN" != 1 ]; then
  RUNNING="$(vm_ssh 'sudo docker exec syncpulse-connector python -c "import agent; print(agent.__version__)"' 2>/dev/null || true)"
  say "Connector version:  ${RUNNING:-unknown (see status.sh)}"
fi
say "Operating system:   $OS_IMAGE (published $OS_IMAGE_DATE; checked $OS_CHECKED)"
say "Mode:               $(mode_label "$MODE") (unchanged; mode.sh changes it)"
say "A restart signs everyone out of the connector page; sign in again."

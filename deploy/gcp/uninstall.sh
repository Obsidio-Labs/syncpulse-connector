#!/usr/bin/env bash
# Remove a SyncPulse Connector install from your Google Cloud project, from Cloud Shell.
#
#   ./deploy/gcp/uninstall.sh --project=<id> [--region=europe-west1] [--zone=<region>-b] \
#     [--prefix=syncpulse] [--delete-data] [--wait-minutes=75] [--force] [--dry-run]
#
# Removes only resources this install made (name prefix + its labels / description). The data
# disk, its snapshot schedule and its snapshots are KEPT unless --delete-data is given and
# confirmed by typing; a later install.sh with the same prefix reuses the kept disk.
# The VM is never stopped while a window is open, unless --force.

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$HERE/lib.sh"

DELETE_DATA=0
usage() { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ "$#" -gt 0 ]; do
  arg="$1"; val=""
  if [[ "$arg" == --*=* ]]; then val="${arg#*=}"; arg="${arg%%=*}"
  elif [ "$#" -gt 1 ] && [[ "$2" != --* ]]; then val="$2"; shift; fi
  case "$arg" in
    --project) PROJECT="$val" ;;
    --region) REGION="$val" ;;
    --zone) ZONE="$val" ;;
    --prefix) PREFIX="$val" ;;
    --wait-minutes) WAIT_MINUTES="$val" ;;
    --delete-data) DELETE_DATA=1 ;;
    --force) FORCE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage 0 ;;
    *) die "unknown option '$arg' (see --help)." ;;
  esac
  shift
done

check_common
[[ "$WAIT_MINUTES" =~ ^[0-9]+$ ]] || die "--wait-minutes must be a number."
step "Remove install '$PREFIX' from $PROJECT"
gc_read projects describe "$PROJECT" --format='value(projectNumber)' >/dev/null 2>&1 \
  || die "project $PROJECT was not found, or your account can't see it."
confirm_project
if [ "$DELETE_DATA" = 1 ] && [ "$DRY_RUN" != 1 ]; then
  say "--delete-data also deletes the connector's data disk $DISK and every snapshot of it:"
  say "the activity log, the mapping, the stored credentials and the collected metrics. This can't be undone."
  printf 'Type "delete %s" to confirm: ' "$DISK"
  read -r typed || true
  typed="${typed%$'\r'}"  # a Windows-style line end
  [ "$typed" = "delete $DISK" ] || die "not confirmed; nothing was removed."
fi

# Never strand a window: once the VM is gone, no restore can run at all.
if owned label compute instances describe "$VM" --zone="$ZONE"; then
  step "Open windows"
  if [ "$FORCE" = 1 ]; then
    say "WARNING: with --force and an open window, the campaigns of that window stay in their"
    say "windowed state (triggered on, untriggered paused) after the connector is removed; you"
    say "then restore them by hand in the ad platforms."
  fi
  window_gate "remove it"
fi

# remove <what> <how> <describe args...> -- <delete args...>
remove() {
  local what="$1" how="$2"; shift 2
  local describe=()
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do describe+=("$1"); shift; done
  shift
  case "$(state_of "$how" "${describe[@]}")" in
    ours) say "  delete  $what"; gc "$@" --quiet ;;
    foreign) say "  skip    $what (not made by this install; left alone)" ;;
    absent) say "  gone    $what" ;;
  esac
}

step "Removing"
remove "Cloud Run service $RUN_SVC" runlabel run services describe "$RUN_SVC" --region="$REGION" -- \
  run services delete "$RUN_SVC" --region="$REGION"
remove "VM $VM" label compute instances describe "$VM" --zone="$ZONE" -- \
  compute instances delete "$VM" --zone="$ZONE"
# Boot disks left unattached by an update.sh that stopped half-way (labelled role=os).
for d in $(spare_os_disks); do
  say "  delete  spare OS disk $d"; gc compute disks delete "$d" --zone="$ZONE" --quiet
done
if [ "$DELETE_DATA" = 1 ]; then
  remove "disk $DISK" label compute disks describe "$DISK" --zone="$ZONE" -- \
    compute disks delete "$DISK" --zone="$ZONE"
  SNAPS="$(gc_read compute snapshots list --filter="labels.app=$APP_LABEL AND labels.install=$PREFIX" \
    --format='value(name)' 2>/dev/null || true)"
  for s in $SNAPS; do
    say "  delete  snapshot $s"; gc compute snapshots delete "$s" --quiet
  done
  remove "snapshot schedule $SNAP_POLICY" desc compute resource-policies describe "$SNAP_POLICY" --region="$REGION" -- \
    compute resource-policies delete "$SNAP_POLICY" --region="$REGION"
fi
remove "internal address $ADDR" desc compute addresses describe "$ADDR" --region="$REGION" -- \
  compute addresses delete "$ADDR" --region="$REGION"
if owned desc compute network-firewall-policies describe "$FW" --global; then
  if grep -qx "$FW_ASSOC" <<< "$(fw_attachments)"; then
    say "  delete  policy attachment $FW_ASSOC"
    gc compute network-firewall-policies associations delete --firewall-policy="$FW" --name="$FW_ASSOC" \
      --global-firewall-policy --quiet
  fi
fi
remove "firewall policy $FW" desc compute network-firewall-policies describe "$FW" --global -- \
  compute network-firewall-policies delete "$FW" --global
# The private DNS zones: a zone can only be deleted once its own records are gone.
for z in "$ZONE_APIS" "$ZONE_PKG"; do
  if owned label dns managed-zones describe "$z"; then
    if [ "$z" = "$ZONE_APIS" ]; then recs=("private.googleapis.com.:A" "*.googleapis.com.:CNAME")
    else recs=("pkg.dev.:A" "*.pkg.dev.:CNAME"); fi
    for r in "${recs[@]}"; do
      if gc_read dns record-sets describe "${r%:*}" --zone="$z" --type="${r##*:}" >/dev/null 2>&1; then
        say "  delete  DNS record ${r%:*} ${r##*:}"
        gc dns record-sets delete "${r%:*}" --zone="$z" --type="${r##*:}" --quiet
      fi
    done
  fi
  remove "private DNS zone $z" label dns managed-zones describe "$z" -- dns managed-zones delete "$z"
done
if owned desc compute routers describe "$ROUTER" --region="$REGION" \
   && gc_read compute routers nats describe "$NAT" --router="$ROUTER" --region="$REGION" >/dev/null 2>&1; then
  say "  delete  NAT $NAT"
  gc compute routers nats delete "$NAT" --router="$ROUTER" --region="$REGION" --quiet
fi
remove "router $ROUTER" desc compute routers describe "$ROUTER" --region="$REGION" -- \
  compute routers delete "$ROUTER" --region="$REGION"
remove "subnet $SUB_VM" desc compute networks subnets describe "$SUB_VM" --region="$REGION" -- \
  compute networks subnets delete "$SUB_VM" --region="$REGION"
# Cloud Run (Direct VPC egress) keeps its addresses in the proxy subnet for a while after the
# service is deleted, often an hour or more; until Google releases them the subnet, and so the
# network, can't be deleted. That is not an error: say so, finish the rest, run again later.
LATER=0
remove_or_later() {
  local what="$1" how="$2"; shift 2
  local describe=() out
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do describe+=("$1"); shift; done
  shift
  case "$(state_of "$how" "${describe[@]}")" in
    ours)
      say "  delete  $what"
      if [ "$DRY_RUN" = 1 ]; then gc "$@" --quiet; return; fi
      if ! out="$(gc "$@" --quiet 2>&1)"; then
        if grep -qiE 'being used|in use|resourceInUseByAnotherResource' <<< "$out"; then
          say "  later   $what is still in use (Google releases Cloud Run's addresses some time after the service is deleted)"
          LATER=1
        else
          printf '%s\n' "$out" >&2
          die "could not delete $what (see above)."
        fi
      fi ;;
    foreign) say "  skip    $what (not made by this install; left alone)" ;;
    absent) say "  gone    $what" ;;
  esac
}
remove_or_later "subnet $SUB_PROXY" desc compute networks subnets describe "$SUB_PROXY" --region="$REGION" -- \
  compute networks subnets delete "$SUB_PROXY" --region="$REGION"
remove_or_later "network $NET" desc compute networks describe "$NET" -- \
  compute networks delete "$NET"
remove "registry $REPO (and its image copies)" label artifacts repositories describe "$REPO" --location="$REGION" -- \
  artifacts repositories delete "$REPO" --location="$REGION"
remove "service account $SA_VM_ID" desc iam service-accounts describe "$SA_VM" -- \
  iam service-accounts delete "$SA_VM"
remove "service account $SA_PROXY_ID" desc iam service-accounts describe "$SA_PROXY" -- \
  iam service-accounts delete "$SA_PROXY"

step "Done"
if [ "$DELETE_DATA" = 1 ]; then
  say "Everything this install made is removed, its data included."
else
  say "Kept: data disk $DISK, snapshot schedule $SNAP_POLICY and its snapshots (about \$2 a month)."
  say "Install again with --prefix=$PREFIX to reuse them, or remove them with:"
  say "  ./deploy/gcp/uninstall.sh --project=$PROJECT --prefix=$PREFIX --delete-data"
fi
say "Also remove by hand if you made them: the Web OAuth client (Google Auth Platform -> Clients)."
if [ "$LATER" = 1 ]; then
  say ""
  say "NOT FINISHED: the proxy subnet / network are still held by Google (see 'later' above)."
  say "Nothing else is left running. Run the same command again in an hour or two to remove them."
  exit 3
fi

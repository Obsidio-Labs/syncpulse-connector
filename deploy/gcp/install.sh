#!/usr/bin/env bash
# Install the SyncPulse Connector in your own Google Cloud project, from Cloud Shell.
#
#   ./deploy/gcp/install.sh --project=<id> --version=<x.y.z> \
#     --connector-digest=sha256:<..> --proxy-digest=sha256:<..> \
#     [--region=europe-west1] [--zone=<region>-b] [--prefix=syncpulse] [--cidr-base=10.10] \
#     [--allow=user:a@example.com,group:g@example.com] [--egress-policy=enforce|log|off] \
#     [--os-image=<cos-stable image name>] [--dry-run]
#
# Re-running converges: what exists is checked and kept, only what is missing is created, and
# nothing made by someone else is ever changed (the script stops instead). A new install is
# always in DRY RUN; going live is mode.sh, together with Obsidio.
# How it works and troubleshooting: deploy/gcp/README.md.

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$HERE/lib.sh"

ALLOW=""; EGRESS_POLICY="enforce"; OS_PIN=""
usage() { sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ "$#" -gt 0 ]; do
  arg="$1"; val=""
  if [[ "$arg" == --*=* ]]; then val="${arg#*=}"; arg="${arg%%=*}"
  elif [ "$#" -gt 1 ] && [[ "$2" != --* ]]; then val="$2"; shift; fi
  case "$arg" in
    --project) PROJECT="$val" ;;
    --region) REGION="$val" ;;
    --zone) ZONE="$val" ;;
    --prefix) PREFIX="$val" ;;
    --cidr-base) CIDR_BASE="$val" ;;
    --allow) ALLOW="$val" ;;
    --egress-policy) EGRESS_POLICY="$val" ;;
    --version) VERSION="$val" ;;
    --connector-digest) CONNECTOR_DIGEST="$val" ;;
    --proxy-digest) PROXY_DIGEST="$val" ;;
    --source-registry) SOURCE_REGISTRY="$val" ;;
    --cosign-pubkey) COSIGN_PUBKEY="$val" ;;
    --os-image) OS_PIN="$val" ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage 0 ;;
    *) die "unknown option '$arg' (see --help)." ;;
  esac
  shift
done

check_common
check_image_args
case "$EGRESS_POLICY" in enforce|log|off) ;; *) die "--egress-policy must be enforce, log or off." ;; esac
[ -z "$OS_PIN" ] || [[ "$OS_PIN" =~ ^cos-[a-z0-9-]{1,60}$ ]] \
  || die "--os-image takes the name of a $COS_FAMILY image, like cos-stable-117-18613-164-38."

step "Project $PROJECT (prefix '$PREFIX', region $REGION, zone $ZONE)"
ACCOUNT="$(gc_read config get-value account 2>/dev/null || true)"
[ -n "$ACCOUNT" ] || die "gcloud is not signed in. In Cloud Shell this is automatic; run 'gcloud auth login' elsewhere."
INFO="$(gc_read projects describe "$PROJECT" --format='value(projectNumber,parent.type)' 2>/dev/null)" \
  || die "project $PROJECT was not found, or your account $ACCOUNT can't see it."
PROJECT_NUMBER="$(printf '%s' "$INFO" | cut -f1)"
PARENT_TYPE="$(printf '%s' "$INFO" | cut -f2)"
BILLING="$(gc_read billing projects describe "$PROJECT" --format='value(billingEnabled)' 2>/dev/null || true)"
[ "$BILLING" != "False" ] || die "billing is off for $PROJECT. Turn it on (Billing in the console) and run again."
[ -n "$ALLOW" ] || ALLOW="user:${ACCOUNT}"
IFS=',' read -r -a ALLOW_LIST <<< "$ALLOW"
for m in "${ALLOW_LIST[@]}"; do
  [[ "$m" =~ ^(user|group|domain|serviceAccount):[^[:space:]]+$ ]] \
    || die "--allow entries look like user:name@example.com or group:team@example.com ('$m')."
done
say "  account $ACCOUNT, project number $PROJECT_NUMBER"
if [ "$PARENT_TYPE" != "organization" ]; then
  say "  NOTE: this project has no Google Cloud organisation. Before the address works, open"
  say "  Security -> Identity-Aware Proxy once in the console and set up the consent screen it asks for."
fi
if [ -n "$OS_PIN" ]; then
  pinned_os "$OS_PIN"
  say "  OS image $OS_PIN (published $PINNED_OS_DATE, $PINNED_OS_STATE), chosen with --os-image; used only if the VM is created now"
fi
confirm_project

step "Names (prefix '$PREFIX'): free, or made by this install"
check_names() {
  local what="$1" how="$2"; shift 2
  [ "$(state_of "$how" "$@")" != foreign ] \
    || die "$what already exists in project $PROJECT but was not made by this install (prefix '$PREFIX'). Choose another --prefix; nothing was changed."
}
check_names "service account $SA_VM_ID" desc iam service-accounts describe "$SA_VM"
check_names "service account $SA_PROXY_ID" desc iam service-accounts describe "$SA_PROXY"
check_names "network $NET" desc compute networks describe "$NET"
check_names "subnet $SUB_VM" desc compute networks subnets describe "$SUB_VM" --region="$REGION"
check_names "subnet $SUB_PROXY" desc compute networks subnets describe "$SUB_PROXY" --region="$REGION"
check_names "router $ROUTER" desc compute routers describe "$ROUTER" --region="$REGION"
check_names "DNS zone $ZONE_APIS" label dns managed-zones describe "$ZONE_APIS"
check_names "DNS zone $ZONE_PKG" label dns managed-zones describe "$ZONE_PKG"
check_names "firewall policy $FW" desc compute network-firewall-policies describe "$FW" --global
check_names "registry $REPO" label artifacts repositories describe "$REPO" --location="$REGION"
check_names "disk $DISK" label compute disks describe "$DISK" --zone="$ZONE"
check_names "snapshot schedule $SNAP_POLICY" desc compute resource-policies describe "$SNAP_POLICY" --region="$REGION"
check_names "internal address $ADDR" desc compute addresses describe "$ADDR" --region="$REGION"
check_names "VM $VM" label compute instances describe "$VM" --zone="$ZONE"
check_names "Cloud Run service $RUN_SVC" runlabel run services describe "$RUN_SVC" --region="$REGION"
say "  ok"

step "APIs"
APIS=(compute.googleapis.com run.googleapis.com iap.googleapis.com artifactregistry.googleapis.com
      networksecurity.googleapis.com logging.googleapis.com cloudresourcemanager.googleapis.com dns.googleapis.com
      googleads.googleapis.com displayvideo.googleapis.com doubleclickbidmanager.googleapis.com)
ENABLED="$(gc_read services list --enabled --format='value(config.name)' 2>/dev/null || true)"
MISSING=()
for a in "${APIS[@]}"; do grep -qx "$a" <<< "$ENABLED" || MISSING+=("$a"); done
if [ "${#MISSING[@]}" -gt 0 ]; then
  say "  enable  ${MISSING[*]}"
  gc services enable "${MISSING[@]}"
  if [[ " ${MISSING[*]} " == *" iap.googleapis.com "* ]]; then
    gc beta services identity create --service=iap.googleapis.com
  fi
else
  say "  ok      all enabled"
fi

step "Service accounts (no project roles)"
ensure "service account $SA_VM_ID" desc iam service-accounts describe "$SA_VM" -- \
  iam service-accounts create "$SA_VM_ID" --display-name="SyncPulse Connector VM" --description="$MARK"
ensure "service account $SA_PROXY_ID" desc iam service-accounts describe "$SA_PROXY" -- \
  iam service-accounts create "$SA_PROXY_ID" --display-name="SyncPulse Connector UI proxy" --description="$MARK"

step "Network"
ensure "network $NET" desc compute networks describe "$NET" -- \
  compute networks create "$NET" --subnet-mode=custom --description="$MARK"
check_range() {  # a subnet of ours with another range was changed by hand: stop
  local name="$1" want="$2" got
  [ "$ENSURED" = exists ] || return 0
  got="$(gc_read compute networks subnets describe "$name" --region="$REGION" --format='value(ipCidrRange)')"
  [ "$got" = "$want" ] || die "subnet $name has range $got, this install expects $want (--cidr-base). Nothing was changed."
}
ensure "subnet $SUB_VM ($VM_RANGE)" desc compute networks subnets describe "$SUB_VM" --region="$REGION" -- \
  compute networks subnets create "$SUB_VM" --network="$NET" --region="$REGION" --range="$VM_RANGE" \
  --enable-private-ip-google-access --description="$MARK"
ENSURED_VM_SUBNET="$ENSURED"
check_range "$SUB_VM" "$VM_RANGE"
ensure "subnet $SUB_PROXY ($PROXY_RANGE)" desc compute networks subnets describe "$SUB_PROXY" --region="$REGION" -- \
  compute networks subnets create "$SUB_PROXY" --network="$NET" --region="$REGION" --range="$PROXY_RANGE" \
  --description="$MARK"
check_range "$SUB_PROXY" "$PROXY_RANGE"
ensure "router $ROUTER" desc compute routers describe "$ROUTER" --region="$REGION" -- \
  compute routers create "$ROUTER" --network="$NET" --region="$REGION" --description="$MARK"
if gc_read compute routers nats describe "$NAT" --router="$ROUTER" --region="$REGION" >/dev/null 2>&1; then
  say "  ok      NAT $NAT"
else
  say "  create  NAT $NAT (outbound only, VM subnet only)"
  gc compute routers nats create "$NAT" --router="$ROUTER" --region="$REGION" \
    --nat-custom-subnet-ip-ranges="$SUB_VM" --auto-allocate-nat-external-ips
fi
PGA="$(gc_read compute networks subnets describe "$SUB_VM" --region="$REGION" \
  --format='value(privateIpGoogleAccess)' 2>/dev/null || true)"
if [ "$PGA" = True ] || [ "$ENSURED_VM_SUBNET" = created ]; then
  say "  ok      Private Google Access on $SUB_VM"
else
  say "  update  turn on Private Google Access on $SUB_VM"
  gc compute networks subnets update "$SUB_VM" --region="$REGION" --enable-private-ip-google-access
fi

step "Google APIs and the image registry through Private Google Access ($GOOGLE_VIP_RANGE)"
# zone_networks_ok <zone>: the zone is visible to this install's network and to nothing else.
zone_networks_ok() {
  local nets
  [ "$ENSURED" = exists ] || return 0
  nets="$(gc_read dns managed-zones describe "$1" \
    --format='value(privateVisibilityConfig.networks[].networkUrl)' | tr ';' '\n' | sed '/^$/d')"
  { [ "$(printf '%s\n' "$nets" | wc -l)" = 1 ] && link_is "$nets" "$NET" "/networks"; } \
    || die "DNS zone $1 is visible to other networks than $NET ($nets). Nothing of it was changed."
}
# dns_record <zone> <name> <type> <rrdatas, comma-separated>: create the record, or converge it.
dns_record() {
  local zone="$1" name="$2" type="$3" data="$4" got want
  want="$(tr ',' '\n' <<< "$data" | sort | paste -sd, -)"
  if got="$(gc_read dns record-sets describe "$name" --zone="$zone" --type="$type" \
       --format='value(rrdatas)' 2>/dev/null)"; then
    got="$(tr ';,' '\n' <<< "$got" | sed '/^$/d' | sort | paste -sd, -)"
    if [ "$got" = "$want" ]; then
      say "  ok      $name $type"
    else
      say "  update  $name $type"
      gc dns record-sets update "$name" --zone="$zone" --type="$type" --ttl=300 --rrdatas="$data"
    fi
  else
    say "  create  $name $type"
    gc dns record-sets create "$name" --zone="$zone" --type="$type" --ttl=300 --rrdatas="$data"
  fi
}
ensure "private DNS zone $ZONE_APIS (googleapis.com, this network only)" label dns managed-zones describe "$ZONE_APIS" -- \
  dns managed-zones create "$ZONE_APIS" --dns-name=googleapis.com. --visibility=private --networks="$NET" \
  --description="$MARK" --labels="$LABELS"
zone_networks_ok "$ZONE_APIS"
dns_record "$ZONE_APIS" "private.googleapis.com." A "$GOOGLE_VIP_IPS"
dns_record "$ZONE_APIS" "*.googleapis.com." CNAME "private.googleapis.com."
ensure "private DNS zone $ZONE_PKG (pkg.dev, this network only)" label dns managed-zones describe "$ZONE_PKG" -- \
  dns managed-zones create "$ZONE_PKG" --dns-name=pkg.dev. --visibility=private --networks="$NET" \
  --description="$MARK" --labels="$LABELS"
zone_networks_ok "$ZONE_PKG"
dns_record "$ZONE_PKG" "pkg.dev." A "$GOOGLE_VIP_IPS"
dns_record "$ZONE_PKG" "*.pkg.dev." CNAME "pkg.dev."

step "Firewall policy $FW (egress: $EGRESS_POLICY)"
ensure "firewall policy $FW" desc compute network-firewall-policies describe "$FW" --global -- \
  compute network-firewall-policies create "$FW" --global --description="$MARK"
if grep -qx "$FW_ASSOC" <<< "$(fw_attachments)"; then
  say "  ok      policy attached to $NET"
else
  say "  create  attach the policy to $NET"
  gc compute network-firewall-policies associations create --firewall-policy="$FW" --network="$NET" \
    --name="$FW_ASSOC" --global-firewall-policy
fi

# fw_rule <priority> <what> <rule flags...>: creates the rule, or updates it when its flags
# changed (the description carries a hash of them). The policy is ours, so its rules converge.
fw_rule() {
  local prio="$1" what="$2"; shift 2
  local spec desc got
  spec="$(printf '%s\n' "$@" | sha256sum | cut -c1-12)"
  desc="$MARK spec=$spec"
  got="$(gc_read compute network-firewall-policies rules describe "$prio" --firewall-policy="$FW" \
    --global-firewall-policy --format='value(description)' 2>/dev/null)" || got="__absent__"
  if [ "$got" = "__absent__" ]; then
    say "  create  rule $prio: $what"
    gc compute network-firewall-policies rules create "$prio" --firewall-policy="$FW" \
      --global-firewall-policy "$@" --enable-logging --description="$desc"
  elif [ "$got" = "$desc" ]; then
    say "  ok      rule $prio: $what"
  elif [[ "$got" == "$MARK"* ]]; then
    say "  update  rule $prio: $what"
    gc compute network-firewall-policies rules update "$prio" --firewall-policy="$FW" \
      --global-firewall-policy "$@" --enable-logging --description="$desc"
  else
    die "rule $prio in $FW was not made by this install; nothing was changed."
  fi
}
FQDNS=""   # rule 1000: the allowlist hosts outside Google (Google goes through rule 1010)
for h in "${CONNECTOR_FQDNS[@]}"; do [[ "$h" == *.googleapis.com ]] || FQDNS="${FQDNS:+$FQDNS,}$h"; done
fw_rule 100 "UI proxy -> connector port 8181" --direction=INGRESS --action=allow \
  --layer4-configs=tcp:8181 --src-ip-ranges="$PROXY_RANGE" --target-service-accounts="$SA_VM"
fw_rule 110 "IAP tunnel -> SSH and 8181" --direction=INGRESS --action=allow \
  --layer4-configs=tcp:22,tcp:8181 --src-ip-ranges="$IAP_TUNNEL_RANGE" --target-service-accounts="$SA_VM"
fw_rule 1000 "connector -> the feed, Meta and TikTok hosts" --direction=EGRESS --action=allow \
  --layer4-configs=tcp:443 --dest-fqdns="$FQDNS" --target-service-accounts="$SA_VM"
fw_rule 1010 "VM -> Google APIs and its image registry (Private Google Access)" --direction=EGRESS \
  --action=allow --layer4-configs=tcp:443 --dest-ip-ranges="$GOOGLE_VIP_RANGE" \
  --target-service-accounts="$SA_VM"
# Rule 1100 (the registry by FQDN, in earlier installs) is retired: the registry goes through rule 1010.
got="$(gc_read compute network-firewall-policies rules describe 1100 --firewall-policy="$FW" \
  --global-firewall-policy --format='value(description)' 2>/dev/null)" || got="__absent__"
if [[ "$got" == "$MARK"* ]]; then
  say "  delete  rule 1100 (retired: the image registry goes through rule 1010)"
  gc compute network-firewall-policies rules delete 1100 --firewall-policy="$FW" --global-firewall-policy
fi
fw_rule 1200 "UI proxy -> the VM" --direction=EGRESS --action=allow \
  --layer4-configs=tcp:8181 --dest-ip-ranges="${VM_IP}/32"
case "$EGRESS_POLICY" in
  enforce) fw_rule 2000 "everything else: DENIED and logged" --direction=EGRESS --action=deny \
             --layer4-configs=all --dest-ip-ranges=0.0.0.0/0 ;;
  log) fw_rule 2000 "everything else: allowed and logged (measuring mode)" --direction=EGRESS \
         --action=allow --layer4-configs=all --dest-ip-ranges=0.0.0.0/0 ;;
  off) if gc_read compute network-firewall-policies rules describe 2000 --firewall-policy="$FW" \
            --global-firewall-policy >/dev/null 2>&1; then
         say "  delete  rule 2000 (--egress-policy=off: outbound traffic is not restricted)"
         gc compute network-firewall-policies rules delete 2000 --firewall-policy="$FW" --global-firewall-policy
       fi ;;
esac

step "Image registry"
ensure "registry $REPO" label artifacts repositories describe "$REPO" --location="$REGION" -- \
  artifacts repositories create "$REPO" --repository-format=docker --location="$REGION" \
  --description="SyncPulse Connector images" --labels="$LABELS"
READERS="$(gc_read artifacts repositories get-iam-policy "$REPO" --location="$REGION" \
  --flatten='bindings[].members' --filter='bindings.role=roles/artifactregistry.reader' \
  --format='value(bindings.members)' 2>/dev/null || true)"
if grep -qx "serviceAccount:$SA_VM" <<< "$READERS"; then
  say "  ok      the VM can read the registry"
else
  say "  create  the VM can read the registry (this repository only)"
  gc artifacts repositories add-iam-policy-binding "$REPO" --location="$REGION" \
    --member="serviceAccount:$SA_VM" --role=roles/artifactregistry.reader
fi

copy_images

step "Data disk and daily snapshots"
ensure "disk $DISK (10 GB)" label compute disks describe "$DISK" --zone="$ZONE" -- \
  compute disks create "$DISK" --size=10GB --type=pd-balanced --zone="$ZONE" --labels="$LABELS"
[ "$ENSURED" = exists ] && say "          (kept from an earlier install: the connector's data is reused)"
ensure "snapshot schedule $SNAP_POLICY (daily, 7 days)" desc compute resource-policies describe "$SNAP_POLICY" --region="$REGION" -- \
  compute resource-policies create snapshot-schedule "$SNAP_POLICY" --region="$REGION" --daily-schedule \
  --start-time=02:00 --max-retention-days=7 --on-source-disk-delete=keep-auto-snapshots \
  --snapshot-labels="$LABELS" --description="$MARK"
POLICIES="$(gc_read compute disks describe "$DISK" --zone="$ZONE" --format='value(resourcePolicies)' 2>/dev/null || true)"
if list_has "$POLICIES" "$SNAP_POLICY"; then
  say "  ok      schedule attached"
else
  say "  create  attach the schedule to $DISK"
  gc compute disks add-resource-policies "$DISK" --resource-policies="$SNAP_POLICY" --zone="$ZONE"
fi

step "Virtual machine (no public address)"
ensure "internal address $ADDR ($VM_IP)" desc compute addresses describe "$ADDR" --region="$REGION" -- \
  compute addresses create "$ADDR" --region="$REGION" --subnet="$SUB_VM" --addresses="$VM_IP" --description="$MARK"
if [ "$ENSURED" = exists ]; then
  got="$(gc_read compute addresses describe "$ADDR" --region="$REGION" --format='value(address)')"
  [ "$got" = "$VM_IP" ] || die "address $ADDR is $got, this install expects $VM_IP (--cidr-base). Nothing was changed."
fi
case "$(state_of label compute instances describe "$VM" --zone="$ZONE")" in
  foreign) die "VM $VM already exists but was not made by this install (prefix '$PREFIX'). Choose another --prefix; nothing of it was changed." ;;
  ours)
    current="$(vm_image)"
    [ "$current" = "$IMAGE_CONNECTOR" ] \
      || die "VM $VM runs another image ($current). To change the version use update.sh; nothing was changed."
    say "  ok      VM $VM (image ${CONNECTOR_DIGEST:0:19}...)"
    [ -z "$OS_PIN" ] || say "  note    --os-image is used only when the VM is created; the VM keeps its boot image (update.sh refreshes it)" ;;
  absent)
    # The newest Container-Optimized OS image, by its exact name (so the record is the image
    # used); DRY RUN; COS automatic updates off (update.sh refreshes the image).
    # --os-image: a named older image instead (testing update.sh --os-only).
    if [ -n "$OS_PIN" ]; then
      MODE="dry-run"; OS_IMAGE="$OS_PIN"; OS_IMAGE_DATE="$PINNED_OS_DATE"; OS_CHECKED="$(today)"
    else
      latest_os
      MODE="dry-run"; OS_IMAGE="$LATEST_OS_IMAGE"; OS_IMAGE_DATE="$LATEST_OS_DATE"; OS_CHECKED="$(today)"
    fi
    CLOUD_INIT="$(mktemp)"
    render_cloud_init "$CLOUD_INIT"
    say "  create  VM $VM (DRY RUN, $OS_IMAGE)"
    gc compute instances create "$VM" --zone="$ZONE" --machine-type=e2-small \
      --image="$OS_IMAGE" --image-project="$COS_PROJECT" --boot-disk-size=10GB --boot-disk-type=pd-balanced \
      --subnet="$SUB_VM" --private-network-ip="$VM_IP" --no-address \
      --service-account="$SA_VM" --scopes=cloud-platform \
      --disk="name=$DISK,device-name=obsidio-data,mode=rw,auto-delete=no" \
      --metadata-from-file="user-data=$CLOUD_INIT" \
      --metadata="enable-oslogin=TRUE,$(vm_metadata)" \
      --labels="$LABELS" --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring
    rm -f "$CLOUD_INIT" ;;
esac

step "Secure entrance (Cloud Run + Identity-Aware Proxy)"
case "$(state_of runlabel run services describe "$RUN_SVC" --region="$REGION")" in
  foreign) die "Cloud Run service $RUN_SVC already exists but was not made by this install (prefix '$PREFIX'). Choose another --prefix; nothing of it was changed." ;;
  ours)
    current="$(gc_read run services describe "$RUN_SVC" --region="$REGION" \
      --format='value(spec.template.spec.containers[0].image)')"
    [ "$current" = "$IMAGE_PROXY" ] \
      || die "Cloud Run service $RUN_SVC runs another image ($current). To change the version use update.sh; nothing was changed."
    say "  ok      Cloud Run service $RUN_SVC" ;;
  absent)
    say "  create  Cloud Run service $RUN_SVC"
    gc run deploy "$RUN_SVC" --image="$IMAGE_PROXY" --region="$REGION" --no-allow-unauthenticated --iap \
      --ingress=all --network="$NET" --subnet="$SUB_PROXY" --vpc-egress=all-traffic \
      --set-env-vars="UPSTREAM=http://${VM_IP}:8181" --service-account="$SA_PROXY" --port=8080 \
      --cpu=1 --memory=256Mi --min-instances=0 --max-instances=2 --concurrency=40 --timeout=300 \
      --labels="$LABELS" ;;
esac
IAP_AGENT="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com"
INVOKERS="$(gc_read run services get-iam-policy "$RUN_SVC" --region="$REGION" --flatten='bindings[].members' \
  --filter='bindings.role=roles/run.invoker' --format='value(bindings.members)' 2>/dev/null || true)"
if grep -qx "$IAP_AGENT" <<< "$INVOKERS"; then
  say "  ok      IAP may call the service"
else
  say "  create  IAP may call the service"
  gc run services add-iam-policy-binding "$RUN_SVC" --region="$REGION" --member="$IAP_AGENT" --role=roles/run.invoker
fi
USERS="$(gc_read iap web get-iam-policy --resource-type=cloud-run --service="$RUN_SVC" --region="$REGION" \
  --flatten='bindings[].members' --filter='bindings.role=roles/iap.httpsResourceAccessor' \
  --format='value(bindings.members)' 2>/dev/null || true)"
for m in "${ALLOW_LIST[@]}"; do
  if grep -qx "$m" <<< "$USERS"; then
    say "  ok      access for $m"
  else
    say "  create  access for $m"
    gc iap web add-iam-policy-binding --resource-type=cloud-run --service="$RUN_SVC" --region="$REGION" \
      --member="$m" --role=roles/iap.httpsResourceAccessor
  fi
done

step "Setup token"
TOKEN=""
if [ "$DRY_RUN" = 1 ]; then
  say "+ (read the one-time setup token from $VM over IAP)"
else
  say "  waiting for the connector's first start (up to 5 minutes)..."
  for _ in $(seq 1 30); do
    TOKEN="$(vm_ssh "sudo sh -c 'if [ -f /mnt/disks/syncpulse/data/store/ui_admin.json ]; then echo ADMIN_SET; elif [ -f /mnt/disks/syncpulse/data/store/setup_token ]; then cat /mnt/disks/syncpulse/data/store/setup_token; fi'" 2>/dev/null || true)"
    [ -n "$TOKEN" ] && break
    sleep "$((POLL_SECONDS / 6))"
  done
fi

URL="$(public_url)"
step "Done"
say "Connector address:  $URL"
case "$TOKEN" in
  ADMIN_SET) say "Setup token:        not needed (the admin password is already set)" ;;
  obs_setup_*) say "Setup token:        $TOKEN   (a one-time password: don't share it)" ;;
  "") [ "$DRY_RUN" = 1 ] || say "Setup token:        not ready yet; run status.sh --project=$PROJECT --prefix=$PREFIX --token in a minute" ;;
esac
say "Google sign-in:     Web application client, redirect URI $URL/oauth/google/callback"
say "TikTok sign-in:     advertiser redirect URL $URL/oauth/tiktok/callback"
say "DRY RUN:            on. Nothing switches on your ad platforms until you go live together with Obsidio."
say "Estimated cost:     about \$20-21 a month (VM ~\$13.50, Cloud NAT ~\$4.70, disks ~\$2,"
say "                    two private DNS zones \$0.40; Cloud Run, registry, snapshots, firewall inspection ~\$0)."
say "Check it:           ./deploy/gcp/status.sh --project=$PROJECT --prefix=$PREFIX"
say "Remove it:          ./deploy/gcp/uninstall.sh --project=$PROJECT --prefix=$PREFIX  (keeps the data disk)"

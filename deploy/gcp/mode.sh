#!/usr/bin/env bash
# Switch an installed SyncPulse Connector between DRY RUN and live, from Cloud Shell.
#
#   ./deploy/gcp/mode.sh --project=<id> --mode=live|dry-run [--prefix=syncpulse] \
#     [--region=europe-west1] [--zone=<region>-b] [--wait-minutes=75] [--force] [--dry-run]
#
# Going live is done together with Obsidio, during the go-live call: you type the project id
# and the word LIVE. Going back to DRY RUN needs only the project id. The mode is stored on the
# VM (metadata syncpulse-mode and its start-up file), so it survives restarts and updates.
# The mode never changes while a window is open: the script waits, then stops. Going back to
# DRY RUN always waits (no --force): a window's restore under DRY RUN would only be simulated.
# --force exists only for going live (the open windows' campaigns are then switched at start).
# Order: ask the connector -> confirm -> wait until no window is open -> stop the VM -> store
# the mode -> start -> health check -> the connector reports the new mode.
# --dry-run prints what would change and changes nothing.

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lib.sh
. "$HERE/lib.sh"

WANT=""
usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ "$#" -gt 0 ]; do
  arg="$1"; val=""
  if [[ "$arg" == --*=* ]]; then val="${arg#*=}"; arg="${arg%%=*}"
  elif [ "$#" -gt 1 ] && [[ "$2" != --* ]]; then val="$2"; shift; fi
  case "$arg" in
    --project) PROJECT="$val" ;;
    --region) REGION="$val" ;;
    --zone) ZONE="$val" ;;
    --prefix) PREFIX="$val" ;;
    --mode) WANT="$val" ;;
    --wait-minutes) WAIT_MINUTES="$val" ;;
    --force) FORCE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage 0 ;;
    *) die "unknown option '$arg' (see --help)." ;;
  esac
  shift
done

check_common
case "$WANT" in
  live|dry-run) ;;
  "") die "give the mode: --mode=live or --mode=dry-run." ;;
  *) die "--mode must be live or dry-run." ;;
esac
[[ "$WAIT_MINUTES" =~ ^[0-9]+$ ]] || die "--wait-minutes must be a number."
if [ "$WANT" = dry-run ] && [ "$FORCE" = 1 ]; then
  die "--force can't be used to go back to DRY RUN: the switch always waits until every open window has ended, so each restore happens for real (under DRY RUN it would only be simulated, and the window's campaigns would stay switched). To stop new windows at once, remove the campaign's mapping on its page in the connector, or ask Obsidio to revoke your feed key: open windows still end and restore for real. Nothing was changed."
fi

step "Mode of install '$PREFIX' in $PROJECT"
PROJECT_NUMBER="$(gc_read projects describe "$PROJECT" --format='value(projectNumber)' 2>/dev/null)" \
  || die "project $PROJECT was not found, or your account can't see it."
owned label compute instances describe "$VM" --zone="$ZONE" \
  || die "no install with prefix '$PREFIX' in $PROJECT (VM $VM). Check --prefix / --zone."
PROXY_RANGE="$(gc_read compute networks subnets describe "$SUB_PROXY" --region="$REGION" --format='value(ipCidrRange)')"
CURRENT="$(vm_mode)"
say "  stored mode:  $(mode_label "$CURRENT")"
vm_running || die "VM $VM is not running. Start it (status.sh shows it) and run this again; nothing was changed."
if [ "$DRY_RUN" = 1 ]; then
  say "+ (ask the connector for its mode over IAP: python -m agent.db mode)"
else
  REPORT="$(connector_mode 2>/dev/null)" \
    || die "could not ask the connector for its mode over IAP. Check that it runs (status.sh); a connector older than this script can't report its mode: update it first with update.sh. Nothing was changed."
  say "  connector:    DRY_RUN=$(sed -n 's/^dry_run_configured=//p' <<< "$REPORT"), runtime started in this mode at $(sed -n 's/^recorded_at=//p' <<< "$REPORT") UTC"
fi
if [ "$CURRENT" = "$WANT" ]; then
  say "Already $(mode_label "$WANT"); nothing was changed."
  exit 0
fi

confirm_project
if [ "$WANT" = live ] && [ "$DRY_RUN" != 1 ]; then
  say ""
  say "LIVE means the connector really switches the mapped campaigns at every window: the"
  say "triggered ones on, the untriggered ones paused, and back at the window's end. Go live only"
  say "together with Obsidio, during the go-live call, after the go-live checks on the connector"
  say "page (Setup -> Go-live checks)."
  printf 'Type LIVE to switch the connector to live mode: '
  typed=""
  read -r typed || true
  typed="${typed%$'\r'}"  # a Windows-style line end
  [ "$typed" = LIVE ] || die "LIVE was not typed; nothing was changed."
fi

step "Wait until no window is open"
if [ "$WANT" = live ]; then
  if [ "$FORCE" = 1 ]; then
    say "WARNING (--force): if a window is open, its campaigns are switched for real when the"
    say "connector starts (it puts every open window's campaigns into their window state)."
  fi
  window_gate "switch to live"
else
  window_gate "switch to DRY RUN" noforce
fi

step "Switch to $(mode_label "$WANT")"
say "  stop    VM $VM"
gc compute instances stop "$VM" --zone="$ZONE"
MODE="$WANT"
IMAGE_CONNECTOR="$(vm_image)"
load_vm_os
write_vm_config
say "  start   VM $VM"
gc compute instances start "$VM" --zone="$ZONE"
wait_healthy

step "Check"
if [ "$DRY_RUN" = 1 ]; then
  say "+ (the connector must report DRY_RUN=$(dry_run_value) over IAP)"
else
  WANT_DR="$(dry_run_value)"; recorded=""
  for _ in $(seq 1 12); do
    REPORT="$(connector_mode 2>/dev/null || true)"
    configured="$(sed -n 's/^dry_run_configured=//p' <<< "$REPORT")"
    recorded="$(sed -n 's/^dry_run_recorded=//p' <<< "$REPORT")"
    if [ -n "$configured" ] && [ "$configured" != "$WANT_DR" ]; then
      die "the connector runs with DRY_RUN=$configured, not $WANT_DR. The stored mode is $(mode_label "$WANT"); look at status.sh --project=$PROJECT --prefix=$PREFIX and tell Obsidio."
    fi
    if [ "$recorded" = "$WANT_DR" ]; then
      say "  ok      the connector runs in $(mode_label "$WANT") (since $(sed -n 's/^recorded_at=//p' <<< "$REPORT") UTC)"
      break
    fi
    sleep "$((POLL_SECONDS / 6))"   # 10 s per try, 2 minutes in all
  done
  if [ "$recorded" != "$WANT_DR" ]; then
    [ "$configured" = "$WANT_DR" ] \
      || die "the connector did not report its mode within 2 minutes. Look at: status.sh --project=$PROJECT --prefix=$PREFIX"
    say "  note    the connector is set to $(mode_label "$WANT"), but its runtime has not started yet"
    say "          (setup not finished?). It starts in $(mode_label "$WANT")."
  fi
fi

step "Done"
if [ "$WANT" = live ]; then
  say "The connector is LIVE: it switches the mapped campaigns for real at every window."
  say "Watch the first window together with Obsidio. Back to DRY RUN (waits for open windows):"
  say "  ./deploy/gcp/mode.sh --project=$PROJECT --prefix=$PREFIX --mode=dry-run"
else
  say "The connector is in DRY RUN again: it decides and logs, and switches nothing."
fi
say "The activity log has a dry_run_changed row for the change."
say "A restart signs everyone out of the connector page; sign in again."

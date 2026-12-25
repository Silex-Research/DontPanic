#!/bin/bash
# Rollback for install.sh. DRY RUN BY DEFAULT, --apply acts and needs root on macOS.
#
# Stops and removes the LaunchDaemons, the helper, its sudoers rule and the service files.
# User homes and accounts stay unless --remove-accounts is given. Homes are then moved to
# "/Users/Deleted Users", never erased. The control directory and logs always stay, closed.
# This script never touches Funnel. It prints the emergency command for you to run. It
# refuses to start until it has verified the disarm, because stopping a watchdog that still
# guards a window would turn Funnel off.
set -euo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
umask 022

ROOT=/opt/kids-harness
BASE='/Library/Application Support/KidsHarness'
CONTROL="$BASE/control"
HELPER=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
BROKER=silexbroker
STAMP=$(date +%Y%m%d-%H%M%S)
APPLY=0 REMOVE=0

say() { printf '%s\n' "$*"; }
die() {
    printf 'uninstall.sh: %s\n' "$*" >&2
    exit 1
}
run() {
    if [ "$APPLY" = 1 ]; then printf '+'; else printf 'would run:'; fi
    printf ' %q' "$@"
    printf '\n'
    [ "$APPLY" = 0 ] || "$@"
}

# Lock STATE until this script ends. The ARM commands of the helper and uninstall.sh exclude
# each other with it, and neither waits.
lock() {
    exec 9<"$CONTROL/STATE" &&
        perl -MFcntl=:flock -e 'open my $state, "<&=9" or exit 1; exit !flock $state, LOCK_EX | LOCK_NB'
}

# Ask the installed code, which rejects every file it cannot read or does not expect. The helper
# removes WINDOW only after a confirmed closure, and HEARTBEAT only once the watchdog has
# finished as well. Until both are gone, stopping the watchdog could change Funnel. Reads only.
check_disarm() {
    (cd "$ROOT/app" && "$ROOT/venv/bin/python" -B -E -s -c '
import sys
from pathlib import Path
try:
    from dontpanic_orchestrate.muse_broker.control_directory import ControlDirectory
    state = ControlDirectory(Path(sys.argv[1])).snapshot()
except Exception as error:
    sys.exit(f"the control state is missing, damaged or unreadable: {error!r}")
if state.window:
    sys.exit("a window is armed")
if state.heartbeat:
    sys.exit("the last window is not finished")' "$CONTROL") 2>&1
}

require_disarm() {
    local problem
    if [ "$APPLY" = 0 ]; then
        problem=$(check_disarm) && problem=disarmed
        say 'would do first, and otherwise change nothing and fail:'
        say "  - lock $CONTROL/STATE until the end, so that no window can be armed meanwhile"
        say '  - verify with the installed code that no window is armed or unfinished'
        say "  control directory now: ${problem:-unverified}"
        say "  to disarm: sudo $HELPER DISARM"
        return
    fi
    problem='the control state is missing, or a window is being armed right now'
    if lock && problem=$(check_disarm); then
        say 'disarm confirmed: no window is armed, and none can be armed until this script ends'
        return
    fi
    die "NOT DISARMED, nothing was changed: $problem
Disarm first, as the owner. This turns Funnel off, and may reset all Funnel and Serve mappings:
  sudo $HELPER DISARM
Then wait ten seconds and repeat. If that does not help, the control state is damaged, the watchdog
is not running or the installation is incomplete. Repeat install.sh --apply --start-services first."
}

# Wait until launchd says itself that it does not know the service, with exit 113 as in the
# helper. Success means that it is still loaded, and any other error proves nothing.
unloaded() { # label
    local code
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        code=0
        launchctl print "system/$1" >/dev/null 2>&1 || code=$?
        [ "$code" != 113 ] || return 0
        sleep 1
    done
    return 1
}

for option in "$@"; do
    case $option in
    --apply) APPLY=1 ;;
    --remove-accounts) REMOVE=1 ;;
    -h | --help)
        say 'usage: uninstall.sh [--apply] [--remove-accounts]'
        exit 0
        ;;
    *) die "unknown option $option" ;;
    esac
done
if [ "$APPLY" = 1 ]; then
    [ "$(uname -s)" = Darwin ] || die '--apply works on macOS only'
    [ "$(id -u)" = 0 ] || die '--apply must run as root, use sudo'
    say 'APPLY: this run changes the system.'
else
    say 'DRY RUN: nothing is changed.'
fi

say ''
say 'If Funnel is on, close it first, from the login that runs Tailscale:'
say '  /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=8443 off && /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel reset'
say ''

require_disarm
run touch "$CONTROL/CLOSED"

# The watchdog goes first. Before the check above, stopping it could have changed Funnel.
for service in watchdog edge broker keycloak; do
    label="com.silex.kidsharness.$service"
    # Bootout also fails for a service that is not loaded, so only unloaded decides.
    run launchctl bootout "system/$label" || :
    run launchctl disable "system/$label"
    [ "$APPLY" = 0 ] || unloaded "$label" ||
        die "launchd does not confirm that $service is unloaded, no file was removed"
done
# Nothing is removed before every service is gone.
run rm -f /Library/LaunchDaemons/com.silex.kidsharness.{watchdog,edge,broker,keycloak}.plist
run rm -f /etc/sudoers.d/kids-harness "$HELPER"
# Enrolled factors live in Keycloak's database. Keep a private copy for recovery.
if [ "$APPLY" = 0 ] || { [ -d "$ROOT/keycloak/data" ] && [ -d "/Users/$BROKER" ]; }; then
    run mv "$ROOT/keycloak/data" "/Users/$BROKER/keycloak-data-$STAMP"
fi
run rm -rf "$ROOT"

if [ "$REMOVE" = 1 ]; then
    for name in "$BROKER" silexkid-user-a silexkid-user-b; do
        if ! id -u "$name" >/dev/null 2>&1; then
            say "account $name is absent"
            continue
        fi
        if [ "$APPLY" = 1 ] && dseditgroup -o checkmember -m "$name" admin >/dev/null 2>&1; then
            die "$name is an administrator, not removing it"
        fi
        run pkill -KILL -u "$name" || :
        run dscl . -delete "/Users/$name"
        if [ "$APPLY" = 0 ] || [ -d "/Users/$name" ]; then
            run mkdir -p '/Users/Deleted Users'
            run chmod 0700 '/Users/Deleted Users'
            run mv "/Users/$name" "/Users/Deleted Users/$name-$STAMP"
        fi
    done
else
    say 'accounts and homes stay, pass --remove-accounts to remove them'
fi

say ''
say "Kept: $BASE (closed), /var/log/kids-harness and /var/log/kids-harness-watchdog.log."
if [ "$APPLY" = 1 ]; then say 'Removed.'; else say 'Dry run complete. Nothing was changed.'; fi

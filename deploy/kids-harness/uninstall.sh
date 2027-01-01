#!/bin/bash
# Rollback for install.sh. DRY RUN BY DEFAULT, --apply acts and needs root on macOS.
#
# Stops and removes the LaunchDaemons, the helper, its sudoers rule and the service files.
# User homes and accounts stay unless --remove-accounts is given. Homes are then moved to
# "/Users/Deleted Users", never erased. The control directory and logs always stay, closed.
# This script never touches Funnel. It prints the emergency command for you to run. It
# refuses to start until it has verified the disarm, because stopping a watchdog that still
# guards a window would turn Funnel off, or leave it on if the window is persistent.
set -euo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
umask 022

SOURCE=$(cd "$(dirname "$0")" && pwd -P)
. "$SOURCE/checks.bash" || exit 1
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

# Ask launchd about a service. Exit 0 means loaded. 113 is launchd's own answer for a service it
# does not know, as in the helper. Any other error proves nothing.
state() { launchctl print "system/$1" >/dev/null 2>&1; }

unloaded() { # label
    local code
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        code=0
        state "$1" || code=$?
        [ "$code" != 113 ] || return 0
        sleep 1
    done
    return 1
}

# Resolve links in the entire path. Compare directory identities so that aliases
# and different spellings on a case-insensitive volume cannot hide the install root.
outside_root() { # path, original directory ID
    local path root_id current
    path=$(realpath "$1") || return 1
    [[ $path = /* ]] && [ "$path" -ef "$1" ] || return 1
    # Across volumes mv would copy and delete, losing the identity we must verify.
    current=$(directory_id "$path") && [ "${current%%:*}" = "${2%%:*}" ] || return 1
    root_id=$(directory_id "$ROOT") || return 1
    [ "$root_id" != absent ] || return 1
    while [ -n "$path" ]; do
        current=$(directory_id "$path") || return 1
        [ "$current" != absent ] && [ "$current" != "$root_id" ] || return 1
        path=${path%/*}
    done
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
say '  /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=443 off && /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel reset'
say ''

require_disarm
run touch "$CONTROL/CLOSED"

# The watchdog goes first. Before the check above, stopping it could have changed Funnel.
for service in watchdog edge broker keycloak; do
    label="com.silex.kidsharness.$service"
    code=0
    [ "$APPLY" = 0 ] || state "$label" || code=$?
    case $code in
    0)
        run launchctl bootout "system/$label" ||
            die "could not unload $service, no file was removed"
        ;;
    113) say "$service is not loaded" ;;
    *) die "launchd does not say whether $service is loaded, no file was removed" ;;
    esac
    run launchctl disable "system/$label"
    [ "$APPLY" = 0 ] || unloaded "$label" ||
        die "launchd does not confirm that $service is unloaded, no file was removed"
done
# Enrolled factors live in Keycloak's database. Nothing is removed before every service is gone
# and a private copy of that data is safe.
data="$ROOT/keycloak/data" home="/Users/$BROKER"
backup="$home/keycloak-data-$STAMP"
if [ "$APPLY" = 0 ]; then
    run mv "$data" "$backup"
else
    kept="no file was removed. Move $data to a safe place, then repeat"
    original=$(enrollment_id) || die "$data is not a directory or could not be inspected, $kept"
    if [ "$original" != absent ]; then
        outside_root "$home" "$original" ||
            die "$home is missing, on another volume or not safely outside $ROOT, $kept"
        target=$(directory_id "$backup") && [ "$target" = absent ] ||
            die "$backup exists already or could not be inspected, $kept"
        run mv "$data" "$backup" || die "the enrollment data could not be moved, $kept"
        saved=$(directory_id "$backup") && [ "$saved" = "$original" ] && outside_root "$backup" "$original" ||
            die "$backup could not be verified, no file was removed. Find the data before you repeat"
    fi
    remaining=$(enrollment_id) && [ "$remaining" = absent ] ||
        die "removal of $data could not be verified, no file was removed"
fi
run rm -f /Library/LaunchDaemons/com.silex.kidsharness.{watchdog,edge,broker,keycloak}.plist
run rm -f /etc/sudoers.d/kids-harness "$HELPER"
run rm -rf "$ROOT"

if [ "$REMOVE" = 1 ]; then
    for name in "$BROKER" silexkid-user-a silexkid-user-b; do
        if [ "$APPLY" = 1 ]; then
            account=$(account_state "$name") || die "could not look up account $name"
            if [ "$account" = absent ]; then
                say "account $name is absent"
                continue
            fi
            [ "$account" = present ] && not_admin "$name" ||
                die "$name is an administrator or could not be checked, not removing it"
        else
            say "would remove $name only after confirming it is a standard account"
        fi
        # Exit 1 means that the account runs no process.
        run pkill -KILL -u "$name" || [ "$?" = 1 ] ||
            die "the processes of $name could not be stopped, not removing it"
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

#!/bin/bash
# Rollback for install.sh. DRY RUN BY DEFAULT, --apply acts and needs root on macOS.
#
# Stops and removes the LaunchDaemons, the helper, its sudoers rule and the service files.
# User homes and accounts stay unless --remove-accounts is given. Homes are then moved to
# "/Users/Deleted Users", never erased. The control directory and logs always stay, closed.
# This script never touches Funnel. It prints the emergency command for you to run. Only a
# watchdog that still guards a window closes that window when it is stopped here.
set -euo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
umask 022

ROOT=/opt/kids-harness
BASE='/Library/Application Support/KidsHarness'
CONTROL="$BASE/control"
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

if [ "$APPLY" = 0 ] || [ -d "$CONTROL" ]; then
    run touch "$CONTROL/CLOSED"
fi

for service in edge broker keycloak watchdog; do
    label="com.silex.kidsharness.$service"
    # Bootout fails for a service that is not loaded. The check below catches real failures.
    run launchctl bootout "system/$label" || :
    run launchctl disable "system/$label"
    run rm -f "/Library/LaunchDaemons/$label.plist"
done
if [ "$APPLY" = 1 ]; then
    for service in edge broker keycloak watchdog; do
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            launchctl print "system/com.silex.kidsharness.$service" >/dev/null 2>&1 || break
            sleep 1
        done
        ! launchctl print "system/com.silex.kidsharness.$service" >/dev/null 2>&1 ||
            die "$service is still loaded, nothing further was removed"
    done
fi

run rm -f /etc/sudoers.d/kids-harness /Library/PrivilegedHelperTools/com.silex.kidsharness.control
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

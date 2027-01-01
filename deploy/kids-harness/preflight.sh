#!/bin/bash
# Read-only readiness report for the kids harness. Changes nothing and needs no root.
# With sudo it also checks the installed configuration, and the broker's private files as
# the broker account.
#
# Exit 0 passed, 1 found problems, 3 INCOMPLETE because a required check could not run.
set -uo pipefail

SOURCE=$(cd "$(dirname "$0")" && pwd -P)
REPO=$(cd "$SOURCE/../.." && pwd -P)
. "$SOURCE/checks.bash" || exit 1
ROOT=/opt/kids-harness
CONTROL='/Library/Application Support/KidsHarness/control'
HELPER=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
TAILSCALE=/Applications/Tailscale.app/Contents/MacOS/Tailscale
CONFIG='' SKIP_TAILSCALE=0 FAILED=0 SKIPPED=0

usage() { printf 'usage: preflight.sh [--config PATH] [--skip-tailscale]\n'; }
while [ "$#" -gt 0 ]; do
    case $1 in
    --config)
        [ "$#" -ge 2 ] || { usage >&2 && exit 2; }
        CONFIG=$2
        shift
        ;;
    --skip-tailscale) SKIP_TAILSCALE=1 ;;
    -h | --help) usage && exit 0 ;;
    *) usage >&2 && exit 2 ;;
    esac
    shift
done

pass() { printf 'PASS  %s\n' "$*"; }
note() { printf 'NOTE  %s\n' "$*"; }
fail() {
    printf 'FAIL  %s\n' "$*"
    FAILED=1
}
# A required check that did not run is neither a pass nor a harmless note.
skip() {
    printf 'SKIP  %s\n' "$*"
    SKIPPED=1
}

if [ "$(uname -s)" = Darwin ]; then
    version=$(sw_vers -productVersion)
    if [ "${version%%.*}" -ge 14 ]; then pass "macOS $version"; else fail "macOS $version is older than 14"; fi
else
    fail 'this is not macOS'
fi

for entry in 8080:keycloak 8443:edge 8791:broker; do
    port=${entry%%:*}
    if ! command -v lsof >/dev/null 2>&1; then
        fail 'lsof is unavailable, ports not checked'
        break
    fi
    # Read like loopback_only in install.sh: only exit 1 and silence mean "no listener".
    code=0
    output=$(lsof -nP -iTCP:"$port" -sTCP:LISTEN -Fn 2>&1) || code=$?
    names=$(printf '%s\n' "$output" | grep -vxE '[pf][0-9]+' | sort -u)
    if [ "$code" = 0 ] && [ "$names" = "n127.0.0.1:$port" ]; then
        note "port $port (${entry#*:}) has a loopback listener"
    elif [ "$code" != 1 ] || [ -n "$output" ]; then
        fail "port $port (${entry#*:}) has a listener beyond loopback or could not be checked, lsof exit $code"
    # Without root lsof hides other accounts' sockets, so also try to connect.
    elif (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
        note "port $port (${entry#*:}) is in use by another account"
    else
        pass "port $port (${entry#*:}) is free"
    fi
done

if [ "$SKIP_TAILSCALE" = 1 ]; then
    skip 'Tailscale checks, because of --skip-tailscale'
elif [ ! -x "$TAILSCALE" ]; then
    fail 'Tailscale.app is not installed'
else
    pass 'Tailscale.app is installed'
    if status=$("$TAILSCALE" status --json 2>/dev/null); then
        # Report capabilities only. The machine name stays out of the output.
        printf '%s' "$status" | python3 -I -c '
import json, sys
data = json.load(sys.stdin)
node = data.get("Self") or {}
caps = set(node.get("CapMap") or {}) | set(node.get("Capabilities") or [])
ready = {"HTTPS certificates": bool(data.get("CertDomains")),
         "Funnel node attribute": any(c.rsplit("/", 1)[-1] == "funnel" for c in caps)}
print("PASS " if data.get("BackendState") == "Running" else "NOTE ", "Tailscale is running")
for name, ok in ready.items():
    print("PASS " if ok else "NOTE ", name, "enabled" if ok else "not enabled, see the rollout guide")
' || skip 'Tailscale status could not be interpreted'
    else
        skip 'Tailscale status is unavailable from this login'
    fi
    case $(exposure_check routes "$TAILSCALE") in
    empty) pass 'no Funnel or serve mapping' ;;
    mapped) fail 'a Funnel or serve mapping exists' ;;
    *) skip 'Funnel status could not be interpreted or is unavailable' ;;
    esac
fi

# An installed local lane must also prove all four surfaces while closed. The
# independently running root observer can see sockets hidden from this login.
case $(exposure_check local "$ROOT/config/model-lanes.json" "$CONTROL") in
absent) note 'no installed local lane, no local execution' ;;
closed) pass 'local listeners, forwarding, routes and policy verified closed' ;;
*) fail 'local exposure evidence missing, unsafe or stale' ;;
esac

for name in silexbroker silexkid-user-a silexkid-user-b; do
    if ! state=$(account_state "$name"); then
        fail "could not look up account $name"
    elif [ "$state" = absent ]; then
        note "account $name is absent, install.sh creates it"
    elif [ "$state" = present ] && not_admin "$name"; then
        pass "account $name is a standard account"
    else
        fail "account $name is an administrator or could not be checked"
    fi
done

INSTALLED=0
if [ -e "$ROOT" ] || [ -e "$CONTROL" ]; then INSTALLED=1; fi
if [ "$INSTALLED" = 0 ]; then
    note 'control directory is absent, install.sh creates it'
elif [ ! -e "$CONTROL" ]; then
    fail 'control directory is missing from an installed system'
elif [ -n "$(find "$CONTROL" -maxdepth 0 -type d -uid 0 ! -perm -020 ! -perm -002 2>/dev/null)" ]; then
    pass "control directory is root-owned, markers: $(ls -A "$CONTROL" | tr '\n' ' ')"
else
    fail 'control directory is not a root-owned directory'
fi

if [ -z "$CONFIG" ]; then
    CONFIG="$ROOT/config/live.json"
    [ -e "$CONFIG" ] || CONFIG="$SOURCE/config/live.example.json"
fi
python="$ROOT/venv/bin/python"
[ -x "$python" ] || python=$(command -v python3)
app="$REPO/scripts" as_broker=''
# Only the broker account may open the broker's private files, so root checks as that account.
if [ "$(id -u)" = 0 ] && [ -d "$ROOT/app" ] && id -u silexbroker >/dev/null 2>&1; then
    app="$ROOT/app" as_broker='sudo -u silexbroker'
fi
if [ ! -r "$CONFIG" ]; then
    skip 'installed configuration is private, repeat with sudo to check it'
else
    for service in edge broker; do
        # shellcheck disable=SC2086  # two words on purpose
        output=$(cd "$app" && $as_broker "$python" -B -E -s -m dontpanic_orchestrate.muse_broker.live \
            "$service" --config "$CONFIG" --check-config 2>&1)
        case $? in
        0) pass "$service configuration is valid" ;;
        3)
            # Never a pass. Only a system without any installation may still be waiting for it.
            if [ "$INSTALLED" = 1 ]; then
                fail "$service is NOT READY, the control state is missing or malformed"
            else
                skip "$service control state does not exist before the installation"
            fi
            ;;
        4) skip "$service secret, signing keys and database need the broker account, not checked" ;;
        *) fail "$service configuration: $output" ;;
        esac
    done
fi

# The gate for the WO-4 window. It has no influence on the result of this report.
if [ "$(id -u)" = 0 ] && [ -x "$HELPER" ] && gate=$("$HELPER" STATUS 2>/dev/null); then
    printf '%s\n' "$gate" | sed -n '/^public window:/,$s/^/GATE  /p'
else
    printf 'GATE  public window: NOT READY, or not known without the helper and sudo\n'
fi

if command -v plutil >/dev/null 2>&1; then
    for file in "$SOURCE"/launchd/*.plist; do
        if plutil -lint -s "$file"; then pass "$(basename "$file")"; else fail "$(basename "$file")"; fi
    done
else
    fail 'plutil is unavailable'
fi

printf '\n'
[ "$FAILED" = 0 ] || {
    printf 'Preflight found problems.\n'
    exit 1
}
[ "$SKIPPED" = 0 ] || {
    printf 'Preflight is INCOMPLETE. Every SKIP line is a required check that did not run.\n'
    exit 3
}
printf 'Preflight passed. Notes describe steps that are still ahead.\n'

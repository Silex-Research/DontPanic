#!/bin/bash
# Ten-second Funnel kill-switch drill. OWNER ONLY.
#
# DRY RUN BY DEFAULT. With --apply it opens a public Funnel for a few seconds, so it needs
# the owner's explicit go for that moment. The edge must be stopped by a control marker
# first: it then answers 503 to everybody, and the drill exposes nothing else.
# Funnel is turned off on every exit path. Run it from the login that runs Tailscale.
set -uo pipefail

TAILSCALE=/Applications/Tailscale.app/Contents/MacOS/Tailscale
TARGET=http://127.0.0.1:8443
LIMIT=10
APPLY=0 HOST=''

usage() { printf 'usage: funnel-kill-drill.sh [--apply --host NAME.TAILNET.ts.net]\n'; }
die() {
    printf 'drill: %s\n' "$*" >&2
    exit 1
}
while [ "$#" -gt 0 ]; do
    case $1 in
    --apply) APPLY=1 ;;
    --host)
        [ "$#" -ge 2 ] || die '--host needs a value'
        HOST=$2
        shift
        ;;
    -h | --help) usage && exit 0 ;;
    *) usage >&2 && exit 2 ;;
    esac
    shift
done

if [ "$APPLY" = 0 ]; then
    cat <<PLAN
DRY RUN: nothing is changed. With --apply this drill would:
  1. stop unless Funnel reports "No serve config" and the loopback edge answers 503
  2. arm a trap that turns Funnel off on every exit
  3. run: $TAILSCALE funnel --https=443 $TARGET
  4. wait up to 60 s until the public address answers 503 through Tailscale's ingress,
     and require exactly one Funnel entry (staged test 4)
  5. run: $TAILSCALE funnel --https=443 off
  6. pass locally only if, within $LIMIT s altogether, the mapping is gone, this Mac no longer
     reaches the public address and the loopback edge still answers 503. A command that hangs
     is killed and fails the drill
Step 4 resolves the public address with a DNS query to 1.1.1.1.
A pass is local evidence. External closure stays UNVERIFIED until you check it from
outside the tailnet, on cellular data. The drill does not open or approve the WO-4 window:
the helper's STATUS shows whether that window is READY or NOT READY.
PLAN
    exit 0
fi

[ "$(uname -s)" = Darwin ] || die 'macOS only'
[ -x "$TAILSCALE" ] || die 'Tailscale.app is not installed'
[[ $HOST =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || die '--host must be the public host name'

# Run a command with a hard limit in seconds, 124 if it ran out. Same as in the helper: the
# parent has to kill, because Go programs, and so Tailscale's, ignore SIGALRM.
limited() {
    perl -e '$limit = shift; exit 124 if $limit < 1;
        defined($child = fork) or exit 127;
        if (!$child) { exec @ARGV; exit 127 }
        $SIG{ALRM} = sub { kill KILL => $child; exit 124 };
        alarm $limit; waitpid $child, 0;
        exit($? & 127 ? 128 + ($? & 127) : $? >> 8)' "$@"
}

code() { # seconds, curl arguments
    local limit=$1
    shift
    limited "$limit" curl --noproxy '*' -s -o /dev/null -m 3 -w '%{http_code}' "$@" 2>/dev/null
}

# Status output must be readable in time. Unknown never counts as closed.
mapped() { # seconds
    local text
    text=$(limited "$1" "$TAILSCALE" funnel status 2>/dev/null) || return 0
    [ "$text" != 'No serve config' ]
}

# The JSON status lists the drill's own foreground session under "Foreground", by session ID.
# Anything else in it, or any other shape, fails the drill.
only_entry() {
    local text
    text=$(limited 3 "$TAILSCALE" funnel status --json 2>/dev/null) &&
        printf '%s' "$text" | python3 -I -c '
import json, sys
host, target = sys.argv[1:]
entry = host + ":443"
status = json.load(sys.stdin)
[session] = status["Foreground"]
expected = {"Foreground": {session: {
    "TCP": {"443": {"HTTPS": True}},
    "Web": {entry: {"Handlers": {"/": {"Proxy": target}}}},
    "AllowFunnel": {entry: True}}}}
# Compared as text, because in Python the number 1 equals True.
sys.exit(json.dumps(status, sort_keys=True) != json.dumps(expected, sort_keys=True))
' "$HOST" "$TARGET" 2>/dev/null
}

# Tailnet DNS would answer with a private address and skip the public ingress.
public_address() {
    dig +short +time=2 +tries=1 @1.1.1.1 "$HOST" A |
        grep -E '^[0-9]+(\.[0-9]+){3}$' | grep -vE '^(10|127|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7]))\.' | head -n 1
}

mapped 3 && die 'Funnel did not confirm an empty configuration, nothing was changed'
answer=$(code 4 "$TARGET/") && [ "$answer" = 503 ] ||
    die 'the loopback edge must answer 503, run the helper with KILL first'

session='' deadline='' proven=0
# The whole shutdown, including the cleanup on exit, shares one deadline. SECONDS counts whole
# seconds and can hide almost one more, so one stays in reserve.
start_shutdown() {
    start=$SECONDS
    deadline=$((start + LIMIT - 1))
}
# Seconds for the next command, never past the deadline. Zero fails it at once.
left() { # at most
    local rest=$((deadline - SECONDS))
    [ "$rest" -lt "$1" ] || rest=$1
    [ "$rest" -gt 0 ] || rest=0
    printf '%s' "$rest"
}
# Fails only if the command had to be killed. It may report an error when the ended session
# already took the mapping along, so mapped decides about every other result.
funnel_off() {
    [ -z "$session" ] || kill "$session" 2>/dev/null
    limited "$(left 3)" "$TAILSCALE" funnel --https=443 off >/dev/null 2>&1
    [ "$?" != 124 ]
}
finish() {
    local status=$?
    trap - EXIT
    [ -n "$deadline" ] || start_shutdown
    if [ "$proven" = 0 ] && { ! funnel_off || mapped "$(left 3)"; }; then
        printf 'FUNNEL MAY STILL BE ON. Run now: %s funnel --https=443 off && %s funnel reset\n' \
            "$TAILSCALE" "$TAILSCALE" >&2
        status=1
    fi
    exit "$status"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP

printf 'Opening Funnel on 443 in front of a stopped edge.\n'
"$TAILSCALE" funnel --https=443 "$TARGET" >/dev/null 2>&1 &
session=$!

address='' answer=''
end=$((SECONDS + 60))
while [ "$SECONDS" -lt "$end" ]; do
    address=$(public_address)
    if [ -n "$address" ]; then
        # A 503 counts only if curl finished without an error.
        answer=$(code 4 --resolve "$HOST:443:$address" "https://$HOST/") || answer=''
        [ "$answer" = 503 ] && break
    fi
    kill -0 "$session" 2>/dev/null || die 'Funnel did not start, check the node attribute and certificates'
    sleep 2
done
[ "$answer" = 503 ] || die 'the public address never answered 503, so closure would prove nothing'
only_entry || die 'Funnel must show exactly one entry, for 443. Staged test 4 fails'
printf 'Public address answers 503 and Funnel has exactly one entry. Closing now.\n'

# Only curl's own "no address", "no connection" and "no answer in time" count, each with 000.
# A TLS, certificate or CA file error proves nothing, and neither does a probe that was killed.
unreachable() {
    local answer status=0
    answer=$(code "$(left 4)" --resolve "$HOST:443:$address" "https://$HOST/") || status=$?
    case $status:$answer in 6:000 | 7:000 | 28:000) ;; *) return 1 ;; esac
}
closed() {
    funnel_off || {
        printf 'drill: turning Funnel off timed out, closure is UNVERIFIED\n' >&2
        return 1
    }
    while [ "$SECONDS" -lt "$deadline" ]; do
        ! mapped "$(left 3)" && unreachable && return
        sleep "$(left 1)"
    done
    return 1
}
start_shutdown
closed || die "FAIL: closure was not proven within $LIMIT s, not even from this Mac"
proven=1
answer=$(code "$(left 4)" "$TARGET/") && [ "$answer" = 503 ] ||
    die "FAIL: the loopback edge did not answer 503 within the $LIMIT s"
elapsed=$((SECONDS - start + 1))
[ "$elapsed" -le "$LIMIT" ] || die "FAIL: the shutdown took longer than $LIMIT s"
printf 'LOCAL PASS: mapping gone and address dead from this Mac within %s s.\n' "$elapsed"
printf 'external closure: UNVERIFIED. Check now from outside the tailnet, on cellular data.\n'
printf 'This does not approve the WO-4 window. See STATUS of the kill-switch helper.\n'

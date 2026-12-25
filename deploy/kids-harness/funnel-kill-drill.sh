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
  1. stop unless Funnel has no mapping on 8443 and the loopback edge answers 503
  2. arm a trap that turns Funnel off on every exit
  3. run: $TAILSCALE funnel --https=8443 $TARGET
  4. wait up to 60 s until the public address answers 503 through Tailscale's ingress,
     and require exactly one Funnel entry (staged test 4)
  5. run: $TAILSCALE funnel --https=8443 off
  6. pass locally only if the mapping is gone and this Mac no longer reaches the public
     address within $LIMIT s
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

code() { curl --noproxy '*' -s -o /dev/null -m 3 -w '%{http_code}' "$@" 2>/dev/null; }

# Status output must be readable. Unknown never counts as closed.
mapped() {
    local text
    text=$("$TAILSCALE" funnel status 2>/dev/null) || return 0
    case $text in *:8443*) return 0 ;; *) return 1 ;; esac
}

# The status prints one https:// line per entry [UNVERIFIED]. Any other shape fails the drill.
only_entry() {
    [ "$("$TAILSCALE" funnel status 2>/dev/null | grep '^https://')" = "https://$HOST:8443 (Funnel on)" ]
}

# Tailnet DNS would answer with a private address and skip the public ingress.
public_address() {
    dig +short +time=2 +tries=1 @1.1.1.1 "$HOST" A |
        grep -E '^[0-9]+(\.[0-9]+){3}$' | grep -vE '^(10|127|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7]))\.' | head -n 1
}

mapped && die 'Funnel already has a mapping on 8443 or its status is unreadable, nothing was changed'
[ "$(code "$TARGET/")" = 503 ] || die 'the loopback edge must answer 503, run the helper with KILL first'

session=''
funnel_off() {
    [ -z "$session" ] || kill "$session" 2>/dev/null
    "$TAILSCALE" funnel --https=8443 off >/dev/null 2>&1
}
finish() {
    local status=$?
    trap - EXIT
    funnel_off
    if mapped; then
        printf 'FUNNEL MAY STILL BE ON. Run now: %s funnel --https=8443 off && %s funnel reset\n' \
            "$TAILSCALE" "$TAILSCALE" >&2
        status=1
    fi
    exit "$status"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP

printf 'Opening Funnel on 8443 in front of a stopped edge.\n'
"$TAILSCALE" funnel --https=8443 "$TARGET" >/dev/null 2>&1 &
session=$!

address='' answer=''
end=$((SECONDS + 60))
while [ "$SECONDS" -lt "$end" ]; do
    address=$(public_address)
    if [ -n "$address" ]; then
        answer=$(code --resolve "$HOST:8443:$address" "https://$HOST:8443/")
        [ "$answer" = 503 ] && break
    fi
    kill -0 "$session" 2>/dev/null || die 'Funnel did not start, check the node attribute and certificates'
    sleep 2
done
[ "$answer" = 503 ] || die 'the public address never answered 503, so closure would prove nothing'
only_entry || die 'Funnel must show exactly one entry, for 8443. Staged test 4 fails'
printf 'Public address answers 503 and Funnel has exactly one entry. Closing now.\n'

start=$SECONDS
funnel_off
while [ $((SECONDS - start)) -le "$LIMIT" ]; do
    if ! mapped && [ "$(code --resolve "$HOST:8443:$address" "https://$HOST:8443/")" = 000 ]; then
        elapsed=$((SECONDS - start))
        [ "$elapsed" -le "$LIMIT" ] || break
        [ "$(code "$TARGET/")" = 503 ] || die 'the loopback edge stopped answering 503'
        printf 'LOCAL PASS: mapping gone and address dead from this Mac within %s s.\n' "$elapsed"
        printf 'external closure: UNVERIFIED. Check now from outside the tailnet, on cellular data.\n'
        printf 'This does not approve the WO-4 window. See STATUS of the kill-switch helper.\n'
        exit 0
    fi
    sleep 1
done
die "FAIL: closure was not proven within $LIMIT s, not even from this Mac"

#!/bin/bash
# The token cases of staged test 5 and the lockout case of staged test 16. OWNER ONLY.
#
# DRY RUN BY DEFAULT. With --apply it signs temporary users in through the running Keycloak
# and sends their tokens to the running edge, all on 127.0.0.1. It needs an open staging
# window with Funnel off. It never changes a client, a flow or a realm setting, and never
# touches Funnel. The temporary users are deleted on every exit path.
set -uo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

SOURCE=$(cd "$(dirname "$0")" && pwd -P)
PYTHON=/opt/kids-harness/venv/bin/python
TESTS="$SOURCE/staged_auth_tests.py"
APPLY=0 HOST=''

usage() { printf 'usage: staged-auth-tests.sh [--apply] [--host NAME.TAILNET.ts.net]\n'; }
die() {
    printf 'staged tests: %s\n' "$*" >&2
    exit 1
}
while [ "$#" -gt 0 ]; do
    case $1 in
    --apply) APPLY=1 ;;
    --host)
        [ "$#" -ge 2 ] || die '--host needs a value'
        HOST=$2
        [[ $HOST =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || die '--host must be the public host name'
        shift
        ;;
    -h | --help) usage && exit 0 ;;
    *) usage >&2 && exit 2 ;;
    esac
    shift
done

if [ "$APPLY" = 0 ]; then
    cat <<'PLAN'
DRY RUN: nothing is changed. With --apply, as root, this script would:
  1. stop unless Funnel reports "No serve config" and kcadm has a valid administrator sign-in
  2. print SHA-256 fingerprints of muse-connector and of the client list
  3. arm a trap that deletes the temporary users on every exit
  4. stop unless the edge answers 401 without a token, so a staging window is open
  5. create three temporary users in silex-kids, with random passwords kept in memory
  6. sign them in as muse-connector and send real and altered tokens to the edge:
       right password without a second factor     refused by Keycloak
       valid token of a third user               403
       unsigned, alg=none, other audience,
       other issuer, no audience                 401
       the same real token after it expired      401
  7. lock one temporary user out with 5 wrong passwords, then try the right one
  8. confirm that the broker still has zero jobs
  9. delete the temporary users and require the same fingerprints as in 2
It takes about six minutes, because the real token has to expire. The names of the temporary
users start with "staged-test-". A run first removes any that an interrupted one left behind.
PLAN
    exit 0
fi

[ "$(uname -s)" = Darwin ] || die 'macOS only'
[ "$(id -u)" = 0 ] || die '--apply must run as root, use sudo'
[ -x "$PYTHON" ] || die 'the harness is not installed'

"$PYTHON" -I -B "$TESTS" prepare || exit 1
before=$("$PYTHON" -I -B "$TESTS" snapshot) || exit 1

child=''
finish() {
    local status=$? after=''
    trap - EXIT
    trap '' INT TERM HUP PIPE
    # Python finishes a kcadm command in progress first, so no user appears after the cleanup.
    if [ -n "$child" ]; then
        kill "$child" 2>/dev/null
        wait "$child" 2>/dev/null
    fi
    if ! "$PYTHON" -I -B "$TESTS" cleanup; then
        printf 'TEMPORARY USERS MAY REMAIN. Run this script again, it deletes them first.\n' >&2
        status=1
    fi
    after=$("$PYTHON" -I -B "$TESTS" snapshot) || status=1
    printf 'Clients after:\n%s\n' "$after"
    if [ "$after" = "$before" ]; then
        printf 'PASS  muse-connector and the client list are unchanged\n'
    else
        printf 'FAIL  muse-connector or the client list differs, or could not be read\n'
        status=1
    fi
    if [ "$status" = 0 ]; then
        printf '\nALL PASS: the token cases of test 5 and the lockout case of test 16.\n'
        printf 'The other staged tests and both watchdog checks still count on their own.\n'
    else
        printf '\nNOT PASSED. Do not record STAGED-PASS.\n'
    fi
    exit "$status"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP PIPE

printf 'Clients before:\n%s\n' "$before"
# In the background, because bash runs a trap at once only while it waits.
"$PYTHON" -I -B "$TESTS" run ${HOST:+--host "$HOST"} &
child=$!
wait "$child"
status=$?
child=''
exit "$status"

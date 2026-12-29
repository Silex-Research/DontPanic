#!/bin/bash
# The token cases of staged test 5 and the lockout case of staged test 16. OWNER ONLY.
#
# DRY RUN BY DEFAULT. With --apply it signs temporary users in through the running Keycloak
# and sends their tokens to the running edge, all on 127.0.0.1. It needs an open staging
# window with Funnel off, and refuses a public one. It never changes a client, a flow or a realm
# setting, and never touches Funnel. An exit trap deletes the temporary users after success,
# errors, Ctrl-C and SIGTERM. Nothing can catch SIGKILL. The next run then deletes them first.
set -uo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

SOURCE=$(cd "$(dirname "$0")" && pwd -P)
PYTHON=/opt/kids-harness/venv/bin/python
TESTS="$SOURCE/staged_auth_tests.py"
# Only root can write that directory, so nobody else can plant, open or hold this lock.
LOCK=/opt/kids-harness/staged-auth.lock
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
    printf '%s\n' 'DRY RUN: nothing is changed. With --apply, as root, this script would:
  1. stop if another run is going, unless Funnel reports "No serve config", and unless kcadm
     has a valid administrator sign-in to the Keycloak on this Mac
  2. delete temporary users that a killed run left behind
  3. stop unless the armed window is a staging window and open, never in a public window. This
     and Funnel are checked again before every request in 4 and 6 to 9, and after 10. If one
     fails from 6 on, only 11 follows
  4. print SHA-256 fingerprints of muse-connector and of all clients with their settings
  5. arm a trap that deletes the temporary users on every exit that can be caught, so not
     after SIGKILL
  6. stop unless muse-connector has exactly one callback and the edge answers 401 without a token
  7. create three temporary users in silex-kids. This script keeps their passwords and TOTP
     secrets in memory. Keycloak stores them in its local database while the users exist
  8. sign them in as muse-connector and send real and altered tokens to the edge:
       right password without a second factor     refused by Keycloak
       valid token of a third user               403
       unsigned, alg=none, other audience,
       other issuer, no audience                 401
       the same real token after it expired      401
  9. lock one temporary user out with 5 wrong passwords, then try the right one
 10. confirm that the broker still has zero jobs
 11. delete the temporary users and require the same fingerprints as in 4
It takes about six minutes, because the real token has to expire. The names of the temporary
users start with "staged-test-".'
    exit "$?"
fi

[ "$(uname -s)" = Darwin ] || die 'macOS only'
[ "$(id -u)" = 0 ] || die '--apply must run as root, use sudo'
[ -x "$PYTHON" ] || die 'the harness is not installed'

# prepare locks this open file. It stays locked until this script and its children have ended.
umask 077
exec 9>>"$LOCK" || die 'cannot open the lock file'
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
        [ "$?" != 3 ] || status=3
    fi
    # 3 means that a user creation timed out and that user was never found, so Keycloak may still
    # add it. An empty list proves nothing then.
    if ! "$PYTHON" -I -B "$TESTS" cleanup || [ "$status" = 3 ]; then
        printf 'TEMPORARY USERS MAY REMAIN. Run this script again, it deletes them first.\n' >&2
        printf 'Or delete them by hand, see step 8 of the rollout guide.\n' >&2
        status=1
    fi
    after=$("$PYTHON" -I -B "$TESTS" verify) || status=1
    printf 'Clients after:\n%s\n' "$after"
    if [ "$after" = "$before" ]; then
        printf 'PASS  the settings of muse-connector and of all other clients are unchanged\n'
    else
        printf 'FAIL  the settings of a client differ, or could not be read\n'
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

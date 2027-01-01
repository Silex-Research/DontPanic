# Shared by the rollout scripts. Callers must check the exit status before using the answer.

# A partially created local record can be invisible to id. Require both the specific
# missing-user diagnostic and a successful directory listing without that record.
account_state() {
    local answer code=0 users
    answer=$(LC_ALL=C id -u "$1" 2>&1) || code=$?
    if [ "$code" = 0 ] && [[ $answer =~ ^[0-9]+$ ]]; then
        printf 'present\n'
        return
    fi
    [ "$code" = 1 ] && [ "$answer" = "id: $1: no such user" ] || return 1
    users=$(dscl . -list /Users 2>&1) || return 1
    awk -v name="$1" '
        $1 == "root" { root = 1 }
        tolower($1) == name || NF != 1 { invalid = 1 }
        END { if (!root || invalid) exit 1; print "absent" }
    ' <<<"$users"
}

not_admin() {
    local answer
    answer=$(dsmemberutil checkmembership -U "$1" -G admin 2>&1) &&
        [ "$answer" = 'user is not a member of the group' ]
}

# Shell file tests hide the difference between ENOENT and inspection errors. Never
# follow a link at the leaf. A directory's device and inode survive a same-volume move.
directory_id() {
    perl -e '
        my @info = lstat $ARGV[0];
        if (@info) {
            die "not a directory: $ARGV[0]\n" unless -d _;
            print "$info[0]:$info[1]\n";
        } elsif ($!{ENOENT}) {
            print "absent\n";
        } else {
            die "cannot inspect $ARGV[0]: $!\n";
        }
    ' "$1"
}

enrollment_id() {
    # Check the parents too. A dangling link would otherwise yield ENOENT.
    directory_id "$ROOT" >/dev/null &&
        directory_id "$ROOT/keycloak" >/dev/null &&
        directory_id "$ROOT/keycloak/data"
}

# Closed preflight only. Never import the broker, contact a model, or request a
# route change. Ignore diagnostic text and emit only a fixed verdict on success.
exposure_check() (
    local python verdict
    if [ -n "${ROOT:-}" ] && [ -x "$ROOT/venv/bin/python" ]; then
        python="$ROOT/venv/bin/python"
    else
        python=$(command -v python3) || exit 1
    fi
    cd "$REPO/scripts" || exit 1
    verdict=$("$python" -B -E -s -m dontpanic_orchestrate.muse_broker.exposure_preflight "$@" 2>/dev/null) || exit 1
    printf '%s\n' "$verdict"
)

#!/bin/bash
# Installer for the kids harness on the Mac Studio.
#
# DRY RUN BY DEFAULT. Without --apply it prints what it would do and changes nothing.
# With --apply it must run as root on macOS. Every step can be repeated safely.
#
# It never downloads, never writes a credential, never enables Funnel and never reopens
# the harness. Each applied run leaves execution CLOSED until the owner reopens it.
# An installed live.json holds reviewed settings and is kept, unless --replace-config is given.
# Services stay stopped, also across reboots, unless --start-services is given.
set -euo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
umask 022

SOURCE=$(cd "$(dirname "$0")" && pwd -P)
REPO=$(cd "$SOURCE/../.." && pwd -P)
. "$SOURCE/checks.bash" || exit 1
ROOT=/opt/kids-harness
BASE='/Library/Application Support/KidsHarness'
CONTROL="$BASE/control"
HELPER=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
SUDOERS=/etc/sudoers.d/kids-harness
DAEMONS=/Library/LaunchDaemons
LOGS=/var/log/kids-harness
PINS="$ROOT/config/pins.conf"
BROKER=silexbroker
WORKERS='silexkid-user-a silexkid-user-b'
PRIVATE="/Users/$BROKER/private"
SAMPLE_PREFIX=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA

APPLY=0 START=0 REPLACE=0 REBUILD_VENV=0
OWNER_UID='' BOT_UID='' ORIGIN='' ARCHIVE='' ARCHIVE_SHA='' JAVA='' PYTHON='' WHEELS=''

usage() {
    cat <<'USAGE'
usage: install.sh [--apply] [options]

  --apply                    make changes (root on macOS only). Default is a dry run.
  --owner-uid N              UID of the owner login, the only one able to reopen
  --bot-uid N                UID of the existing bot login
  --origin URL               public origin, https://<host> (Funnel on port 443)
  --keycloak-archive PATH    local Keycloak release archive (.tar.gz)
  --keycloak-sha256 HEX      its SHA-256, taken from a source you trust
  --java-home PATH           root-owned Java home supported by that Keycloak release
  --python PATH              root-owned Python 3.11 or later
  --wheels DIR               local wheels matching deploy/kids-harness/requirements.txt
  --start-services           also start the LaunchDaemons. Never touches Funnel.
  --replace-config           replace an installed live.json with a fresh one from the example,
                             and lose its reviewed settings. The old file stays beside it.
USAGE
}

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die() {
    printf 'install.sh: %s\n' "$*" >&2
    exit 1
}
run() {
    if [ "$APPLY" = 1 ]; then
        printf '+'
        printf ' %q' "$@"
        printf '\n'
        "$@"
    else
        printf 'would run:'
        printf ' %q' "$@"
        printf '\n'
    fi
}

while [ "$#" -gt 0 ]; do
    case $1 in
    --apply) APPLY=1 ;;
    --start-services) START=1 ;;
    --replace-config) REPLACE=1 ;;
    -h | --help)
        usage
        exit 0
        ;;
    --owner-uid | --bot-uid | --origin | --keycloak-archive | --keycloak-sha256 | --java-home | \
        --python | --wheels)
        [ "$#" -ge 2 ] || die "$1 needs a value"
        case $1 in
        --owner-uid) OWNER_UID=$2 ;;
        --bot-uid) BOT_UID=$2 ;;
        --origin) ORIGIN=$2 ;;
        --keycloak-archive) ARCHIVE=$2 ;;
        --keycloak-sha256) ARCHIVE_SHA=$(printf '%s' "$2" | tr 'A-F' 'a-f') ;;
        --java-home) JAVA=$2 ;;
        --python) PYTHON=$2 ;;
        --wheels) WHEELS=$2 ;;
        esac
        shift
        ;;
    *)
        usage >&2
        die "unknown option $1"
        ;;
    esac
    shift
done

matches() { [[ $1 =~ ^($2)$ ]]; }

# True when the resolved path and all its parents belong to root and nobody outside the
# admin group can write them. Otherwise another account could swap code run by services.
root_owned() {
    local path
    path=$(realpath "$1") || return 1
    while :; do
        [ -n "$(find "$path" -maxdepth 0 -uid 0 ! -perm -002 \
            \( ! -perm -020 -o -gid 0 -o -gid 80 \))" ] || return 1
        [ "$path" != / ] || return 0
        path=$(dirname "$path")
    done
}

saved() { [ ! -f "$PINS" ] || sed -n "s/^$1=\(.*\)\$/\1/p" "$PINS"; }

# Keep identity stable across runs. Changing it needs an uninstall and a new realm.
pinned() {
    local old
    old=$(saved "$1")
    if [ "$1" = ORIGIN ] && [ -n "$2" ] && { [ "$old" = "$2:8443" ] || [ "$old" = "$2" ]; } &&
        matches "$old" 'https://[a-z0-9-]+(\.[a-z0-9-]+)+:8443'; then
        old=$2
    fi
    [ -z "$old" ] || [ -z "$2" ] || [ "$old" = "$2" ] || die "$1 differs from the pinned value"
    printf '%s' "${old:-$2}"
}

# An installation from before Funnel moved to port 443 pinned https://<host>:8443. The same
# host without that port is the same identity, so it is accepted and pinned again. Any other
# change of the origin is still refused.
migrate_origin() {
    local old
    old=$(saved ORIGIN)
    matches "$old" 'https://[a-z0-9-]+(\.[a-z0-9-]+)+:8443' || return 0
    if [ "$ORIGIN" = "${old%:8443}" ] || [ "$ORIGIN" = "$old" ]; then
        ORIGIN=${old%:8443}
        say "moving the pinned origin $old to $ORIGIN, for Funnel on port 443"
    else
        die "ORIGIN is pinned as $old. Pass --origin ${old%:8443} to move it to Funnel on port 443"
    fi
}

require_no_enrollment() {
    local data="$ROOT/keycloak/data" state
    state=$(enrollment_id) && [ "$state" = absent ] ||
        die "cannot confirm $data is absent. Preserve it outside $ROOT before replacing Keycloak"
}

# Make one decision. A second, transient probe failure must never trigger removal.
check_python() {
    if [ -x "$ROOT/venv/bin/python" ] && root_owned "$ROOT/venv/bin/python" &&
        "$ROOT/venv/bin/python" -I -c 'import cryptography' 2>/dev/null; then
        return
    fi
    [ -x "$PYTHON" ] && root_owned "$PYTHON" || die '--python must be a root-owned executable'
    "$PYTHON" -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die 'Python 3.11 or later is required'
    [ -d "$WHEELS" ] || die '--wheels must name a local directory'
    REBUILD_VENV=1
}

check_inputs() {
    step 'Check inputs'
    if [ "$APPLY" = 0 ]; then
        for pair in "owner-uid=$OWNER_UID" "bot-uid=$BOT_UID" "origin=$ORIGIN" \
            "keycloak-archive=$ARCHIVE" "keycloak-sha256=$ARCHIVE_SHA" "java-home=$JAVA" \
            "python=$PYTHON" "wheels=$WHEELS"; do
            [ -n "${pair#*=}" ] || say "note: --${pair%%=*} is required for the first --apply"
        done
        return
    fi
    [ "$(uname -s)" = Darwin ] || die '--apply works on macOS only'
    [ "$(id -u)" = 0 ] || die '--apply must run as root, use sudo'
    OWNER_UID=$(pinned OWNER_UID "$OWNER_UID") || exit 1
    BOT_UID=$(pinned BOT_UID "$BOT_UID") || exit 1
    ORIGIN=$(pinned ORIGIN "$ORIGIN") || exit 1
    migrate_origin
    local uid enrollment
    for uid in "$OWNER_UID" "$BOT_UID"; do
        matches "$uid" '[1-9][0-9]{2,8}' && [ "$uid" -ge 500 ] || die 'owner and bot UIDs are required'
        id -nu "$uid" >/dev/null 2>&1 || die "UID $uid does not exist"
    done
    [ "$OWNER_UID" != "$BOT_UID" ] || die 'owner and bot must be different accounts'
    matches "$ORIGIN" 'https://[a-z0-9-]+(\.[a-z0-9-]+)+' ||
        die '--origin must be https://<host>, without a port, for Funnel on port 443'
    enrollment=$(enrollment_id) || die 'cannot safely inspect Keycloak enrollment data'
    [ "$enrollment" = absent ] || [ -e "$ROOT/keycloak/bin/kc.sh" ] ||
        die "bin/kc.sh is missing. Preserve $ROOT/keycloak/data outside $ROOT before replacing Keycloak"
    if [ ! -e "$ROOT/keycloak/bin/kc.sh" ] || [ -n "$ARCHIVE" ]; then
        [ -f "$ARCHIVE" ] || die '--keycloak-archive must name a local file'
        matches "$ARCHIVE_SHA" '[0-9a-f]{64}' || die '--keycloak-sha256 is required'
    fi
    if [ ! -e "$ROOT/java/bin/java" ] || [ -n "$JAVA" ]; then
        [ -x "$JAVA/bin/java" ] && root_owned "$JAVA/bin/java" || die '--java-home must be root-owned'
    fi
    check_python
    say 'inputs accepted'
}

next_uid() { # Check again for the name while looking for a free UID.
    dscl . -list /Users UniqueID 2>&1 | awk -v name="$1" '
        $1 == "root" && $2 == "0" { root = 1 }
        NF != 2 || $2 !~ /^-?[0-9]+$/ || tolower($1) == name { invalid = 1 }
        { used[$2] = 1 }
        END {
            if (!root || invalid) exit 1
            for (i = 601; i < 700; i++) if (!(i in used)) { print i; exit }
        }'
}

ensure_account() {
    local name=$1 home="/Users/$1" uid state
    if [ "$APPLY" = 0 ]; then
        say "would check account $name and create it only if confirmed absent"
        state=preview
    else
        state=$(account_state "$name") || die "could not look up account $name"
    fi
    case $state in
    present)
        say "account $name exists"
        ;;
    absent | preview)
        uid='<next-free-uid>'
        if [ "$APPLY" = 1 ]; then
            uid=$(next_uid "$name") || die "could not confirm a free UID for $name"
            [ -n "$uid" ] || die 'no free UID between 601 and 699'
        fi
        run dscl . -create "$home"
        # A star matches no password, so nobody can log in to a service account.
        run dscl . -create "$home" Password '*'
        run dscl . -create "$home" UserShell /usr/bin/false
        run dscl . -create "$home" RealName "$name"
        run dscl . -create "$home" IsHidden 1
        run dscl . -create "$home" NFSHomeDirectory "$home"
        run dscl . -create "$home" PrimaryGroupID 20
        run dscl . -create "$home" UniqueID "$uid"
        ;;
    *) die "could not look up account $name" ;;
    esac
    if [ "$APPLY" = 1 ]; then
        not_admin "$name" || die "$name is an administrator or could not be checked, refusing to continue"
        [ ! -L "$home" ] || die "$home is a symlink"
    fi
    run mkdir -p "$home"
    run chown "$name:staff" "$home"
    run chmod 0700 "$home"
}

# Swap a finished file into place. Root owns it and other accounts cannot write it.
place() { # source destination mode
    run cp "$1" "$2.new"
    run chown root:wheel "$2.new"
    run chmod "$3" "$2.new"
    run mv -f "$2.new" "$2"
}

# Fill the sample identity in a shipped file. UIDs go first, random values last.
render() { # source destination mode owner
    if [ "$APPLY" = 0 ]; then
        say "would render: $1 -> $2 (owner $4, mode $3)"
        return
    fi
    # The destination can sit in a directory that the broker account owns, such as
    # keycloak/data/import. That account could plant a symlink at the destination or
    # at a predictable temporary name, so root never writes through a path name here.
    # The content goes to a fresh temporary file, created exclusively under a random
    # name, inside the destination directory opened component by component without
    # following symlinks. Owner and mode are set on that open file, and it is renamed
    # over the destination name, which replaces a symlink instead of following it.
    sed -e "s|9001|$OWNER_UID|g" -e "s|9002|$BOT_UID|g" -e "s|9003|$BROKER_UID|g" \
        -e "s|9004|$USER_A_UID|g" -e "s|9005|$USER_B_UID|g" \
        -e "s|https://kids-harness.example.invalid|$ORIGIN|g" \
        -e "s|$SAMPLE_PREFIX|$PREFIX|g" \
        -e "s|00000000-0000-4000-8000-00000000000a|$SUB_A|g" \
        -e "s|00000000-0000-4000-8000-00000000000b|$SUB_B|g" "$1" |
        "$SAFE_PYTHON" -I <(cat <<'PY'
import grp
import os
import pwd
import secrets
import stat
import sys

destination, mode, owner = sys.argv[1:4]


def refuse(reason):
    sys.stderr.write("install.sh: refusing to render %s: %s\n" % (destination, reason))
    sys.exit(1)


def open_directory(path):
    """Open an absolute directory without following a symlink in any component."""
    if not path.startswith("/"):
        refuse("the destination must be an absolute path")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            os.close(fd)
            refuse("the destination must not contain ..")
        try:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError as error:
            os.close(fd)
            refuse("cannot open directory %s without following links (%s)" % (part, error.strerror))
        os.close(fd)
        fd = child
    return fd


data = sys.stdin.buffer.read()
parent, name = os.path.split(destination)
if not name or name in (".", ".."):
    refuse("the destination must name a file")
user, _, group = owner.partition(":")
try:
    uid = pwd.getpwnam(user).pw_uid
    gid = grp.getgrnam(group).gr_gid if group else -1
    bits = int(mode, 8)
except (KeyError, ValueError):
    refuse("unknown owner or mode")
directory = open_directory(parent or "/")
temporary = None
try:
    try:
        existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    if existing is not None and not (stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode)):
        refuse("the destination is neither a regular file nor a symlink")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    for _ in range(16):
        candidate = ".render-" + secrets.token_hex(16)
        try:
            fd = os.open(candidate, flags, 0o600, dir_fd=directory)
        except FileExistsError:
            continue
        temporary = candidate
        break
    if temporary is None:
        refuse("could not create a temporary file")
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fchown(fd, uid, gid)
        os.fchmod(fd, bits)
    finally:
        os.close(fd)
    # rename replaces whatever the name holds now, and never writes through a symlink.
    os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    temporary = None
finally:
    if temporary is not None:
        try:
            os.unlink(temporary, dir_fd=directory)
        except OSError:
            pass
    os.close(directory)
PY
) "$2" "$3" "$4"
    say "+ rendered $2"
}

install_code() {
    step 'Install the services, root-owned'
    run mkdir -p "$ROOT/config" "$ROOT/app.new/dontpanic_orchestrate/muse_broker"
    run chown root:wheel "$ROOT" "$ROOT/config"
    run chmod 0755 "$ROOT" "$ROOT/config"
    run cp "$REPO/scripts/dontpanic_orchestrate/__init__.py" "$ROOT/app.new/dontpanic_orchestrate/"
    run cp "$REPO"/scripts/dontpanic_orchestrate/muse_broker/*.py "$ROOT/app.new/dontpanic_orchestrate/muse_broker/"
    run chown -R root:wheel "$ROOT/app.new"
    run chmod -R u=rwX,go=rX "$ROOT/app.new"
    run rm -rf "$ROOT/app"
    run mv "$ROOT/app.new" "$ROOT/app"
    if [ "$APPLY" = 1 ] && [ "$REBUILD_VENV" = 0 ]; then
        say 'Python environment already present'
    else
        run rm -rf "$ROOT/venv"
        run "${PYTHON:-<python>}" -I -m venv "$ROOT/venv"
        run "$ROOT/venv/bin/python" -I -m pip install --no-index --only-binary :all: --require-hashes \
            --find-links "${WHEELS:-<wheels>}" -r "$SOURCE/requirements.txt"
    fi
    [ -z "$JAVA" ] && [ "$APPLY" = 1 ] || run ln -sfn "${JAVA:-<java-home>}" "$ROOT/java"
}

install_keycloak() {
    step 'Install Keycloak from the local archive'
    if [ "$APPLY" = 0 ]; then
        say "would copy ${ARCHIVE:-<archive>}, require SHA-256 ${ARCHIVE_SHA:-<sha256>}, then unpack to $ROOT/keycloak"
        say "with data and lib/quarkus owned by $BROKER, or keep an installed release and change no owner in it"
        return
    fi
    if [ -e "$ROOT/keycloak/bin/kc.sh" ]; then
        [ -z "$ARCHIVE_SHA" ] || [ "$ARCHIVE_SHA" = "$(cat "$ROOT/keycloak/.archive-sha256")" ] ||
            die 'another Keycloak release is installed, run uninstall.sh first'
        # The broker account can plant hard links in the directories it owns. A chown by root
        # would give it the linked files, so a repeated run only checks and repairs nothing.
        local path
        for path in "$ROOT/keycloak" "$ROOT/keycloak"/{data,data/import,lib,lib/quarkus}; do
            [ ! -L "$path" ] && [ -d "$path" ] || die "$path is not a real directory"
        done
        say 'Keycloak already present'
    else
        # Enrolled factors live in this database, and the replacement below would erase them.
        require_no_enrollment
        # Hash a root-owned copy, so that the file cannot change between check and use.
        run cp "$ARCHIVE" "$ROOT/keycloak.archive"
        if [ "$(shasum -a 256 "$ROOT/keycloak.archive" | cut -d' ' -f1)" != "$ARCHIVE_SHA" ]; then
            rm -f "$ROOT/keycloak.archive"
            die 'Keycloak archive does not match --keycloak-sha256'
        fi
        run rm -rf "$ROOT/keycloak.new"
        run mkdir "$ROOT/keycloak.new"
        run tar -xf "$ROOT/keycloak.archive" -C "$ROOT/keycloak.new" --strip-components 1
        run rm -f "$ROOT/keycloak.archive"
        [ -f "$ROOT/keycloak.new/bin/kc.sh" ] || die 'archive does not contain bin/kc.sh'
        printf '%s\n' "$ARCHIVE_SHA" >"$ROOT/keycloak.new/.archive-sha256"
        run chown -R root:wheel "$ROOT/keycloak.new"
        run chmod -R go-w "$ROOT/keycloak.new"
        # Keycloak writes its database and its build output. Everything else stays root-owned.
        run mkdir -p "$ROOT/keycloak.new/data/import" "$ROOT/keycloak.new/lib/quarkus"
        run chown -R "$BROKER:staff" "$ROOT/keycloak.new/data" "$ROOT/keycloak.new/lib/quarkus"
        run chmod 0700 "$ROOT/keycloak.new/data"
        require_no_enrollment
        run rm -rf "$ROOT/keycloak"
        run mv "$ROOT/keycloak.new" "$ROOT/keycloak"
    fi
}

pin_identity() {
    step 'Pin identity'
    if [ "$APPLY" = 0 ]; then
        say "would record the owner, bot, broker and worker UIDs, the origin, a fresh random URL prefix"
        say "and two user IDs in $PINS (root only, 0600), or keep the recorded ones"
        return
    fi
    BROKER_UID=$(id -u "$BROKER")
    USER_A_UID=$(id -u silexkid-user-a)
    USER_B_UID=$(id -u silexkid-user-b)
    local count
    count=$(printf '%s\n' "$OWNER_UID" "$BOT_UID" "$BROKER_UID" "$USER_A_UID" "$USER_B_UID" | sort -u | wc -l)
    [ "$count" -eq 5 ] || die 'owner, bot, broker and worker UIDs must all differ'
    pinned BROKER_UID "$BROKER_UID" >/dev/null || exit 1
    pinned USER_A_UID "$USER_A_UID" >/dev/null || exit 1
    pinned USER_B_UID "$USER_B_UID" >/dev/null || exit 1
    PREFIX=$(saved PREFIX)
    SUB_A=$(saved SUB_A)
    SUB_B=$(saved SUB_B)
    [ -n "$PREFIX" ] || PREFIX=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n')
    [ -n "$SUB_A" ] || SUB_A=$(uuidgen | tr 'A-F' 'a-f')
    [ -n "$SUB_B" ] || SUB_B=$(uuidgen | tr 'A-F' 'a-f')
    matches "$PREFIX" '[A-Za-z0-9_-]{43}' || die 'could not generate a URL prefix'
    matches "$SUB_A" '[0-9a-f-]{36}' && matches "$SUB_B" '[0-9a-f-]{36}' && [ "$SUB_A" != "$SUB_B" ] ||
        die 'could not generate user IDs'
    (
        umask 077
        for name in OWNER_UID BOT_UID BROKER_UID USER_A_UID USER_B_UID ORIGIN PREFIX SUB_A SUB_B; do
            printf '%s=%s\n' "$name" "${!name}"
        done >"$PINS.new"
    )
    chown root:wheel "$PINS.new"
    mv -f "$PINS.new" "$PINS"
    say "+ recorded $PINS"
}

# Each top-level origin in a live.json, one per line. Repeated fields all count.
live_origins() { # live.json
    "$SAFE_PYTHON" -I -c '
import json, sys
for name, value in json.load(open(sys.argv[1]), object_pairs_hook=list):
    if name == "origin":
        print(value)
' "$1"
}

# A kept live.json from before Funnel moved to port 443 still names https://<host>:8443.
# Only that origin changes, and only to the pinned one. Every reviewed setting stays.
# The caller sets the final owner, mode and read access.
migrate_live_origin() { # live.json
    local old="$ORIGIN:8443" origins
    [ "$APPLY" = 1 ] || return 0
    origins=$(live_origins "$1") || die "cannot read the origin in $1, fix it by hand"
    grep -qxF "$old" <<<"$origins" || return 0
    [ "$origins" = "$old" ] || die "$1 names both the old and the new origin, fix it by hand"
    # The copy holds the private URL prefix, so it is never readable by others. A leftover
    # from an interrupted run would keep its own mode.
    rm -f "$1.migrating"
    (
        umask 077
        "$SAFE_PYTHON" -I -c '
import re, sys
path, old, new = sys.argv[1:]
field = r"(\"origin\"\s*:\s*\")" + re.escape(old) + "\""
sys.stdout.write(re.sub(field, r"\g<1>" + new + "\"", open(path).read()))
' "$1" "$old" "$ORIGIN" >"$1.migrating"
    ) || die "could not move the origin in $1"
    [ "$(live_origins "$1.migrating")" = "$ORIGIN" ] || die "$1 still names $old, fix it by hand"
    mv -f "$1.migrating" "$1"
    say "+ moved the origin in $1 from $old to $ORIGIN"
}

# The owner reviews live.json after the first run: callback, clients, routes, token type.
install_live_config() {
    local file="$ROOT/config/live.json"
    [ ! -L "$file" ] || die "$file is a symlink"
    if [ -e "$file" ] && [ "$REPLACE" = 0 ]; then
        say "keeping the reviewed $file. Pass --replace-config to replace it."
        migrate_live_origin "$file"
    else
        if [ -e "$file" ]; then
            say "REPLACING the reviewed $file. The old one becomes live.json.previous."
            run cp -p "$file" "$file.previous"
        elif [ "$APPLY" = 0 ]; then
            say "$file is not installed yet. Later runs keep it, unless --replace-config is given."
        fi
        render "$SOURCE/config/live.example.json" "$file" 0600 root:wheel
    fi
    # The URL prefix is private. Only root and the services may read it.
    run chown root:wheel "$file"
    run chmod 0600 "$file"
    run chmod -N "$file"
    run chmod +a "user:$BROKER allow read" "$file"
}

# Create or check the broker's private directory without following symlinks. The broker
# owns its home, so it could replace private with a symlink before a repeated run, and
# a root chown or chmod by path would then change the link's target. The home and the
# directory are opened component by component with O_NOFOLLOW, and owner and mode are
# set on the opened directory itself.
ensure_private() {
    if [ "$APPLY" = 0 ]; then
        say "would create $PRIVATE (owner $BROKER:staff, mode 0700) unless it is a symlink"
        return
    fi
    "$SAFE_PYTHON" -I <(cat <<'PY'
import grp
import os
import pwd
import stat
import sys

private, broker = sys.argv[1:3]


def refuse(reason):
    sys.stderr.write("install.sh: refusing %s: %s\n" % (private, reason))
    sys.exit(1)


home, name = os.path.split(private)
if not home.startswith("/") or not name or name in (".", ".."):
    refuse("it must be an absolute path")
try:
    uid = pwd.getpwnam(broker).pw_uid
except KeyError:
    refuse("the broker account does not exist")
fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
for part in home.split("/"):
    if part in ("", "."):
        continue
    if part == "..":
        os.close(fd)
        refuse("its parent must not contain ..")
    try:
        child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    except OSError as error:
        os.close(fd)
        refuse("cannot open %s without following links (%s)" % (part, error.strerror))
    os.close(fd)
    fd = child
home_fd = fd
try:
    try:
        os.mkdir(name, 0o700, dir_fd=home_fd)
    except FileExistsError:
        pass
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd)
    except OSError as error:
        refuse("it is a symlink or not a directory (%s)" % error.strerror)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            refuse("it is not a directory")
        os.fchown(fd, uid, grp.getgrnam("staff").gr_gid)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
finally:
    os.close(home_fd)
PY
) "$PRIVATE" "$BROKER"
    say "+ prepared $PRIVATE"
}

# The no-follow writes below run under the Python that check_python already accepted:
# the installed environment when it works, otherwise the root-owned --python. Never the
# system stub. On a repeat run the environment exists before configuration is written.
select_safe_python() {
    if [ -x "$ROOT/venv/bin/python" ] && root_owned "$ROOT/venv/bin/python" &&
        "$ROOT/venv/bin/python" -I -c 'import cryptography' 2>/dev/null; then
        SAFE_PYTHON=$ROOT/venv/bin/python
    else
        SAFE_PYTHON=$PYTHON
    fi
    [ -n "$SAFE_PYTHON" ] && [ -x "$SAFE_PYTHON" ] && root_owned "$SAFE_PYTHON" ||
        die 'no root-owned Python is available to write configuration safely'
}
install_config() {
    step 'Install configuration, no credentials'
    [ "$APPLY" = 0 ] || select_safe_python
    install_live_config
    render "$SOURCE/keycloak/keycloak.conf" "$ROOT/keycloak/conf/keycloak.conf" 0600 "$BROKER:staff"
    # Keycloak imports this on its first start only, and skips a realm that exists.
    render "$SOURCE/keycloak/silex-kids-realm.json" \
        "$ROOT/keycloak/data/import/silex-kids-realm.json" 0600 "$BROKER:staff"
    ensure_private
    run mkdir -p "$LOGS"
    run chown "$BROKER:staff" "$LOGS"
    run chmod 0700 "$LOGS"
}

close_controls() {
    step 'Close execution before anything else changes'
    run mkdir -p "$BASE" "$CONTROL"
    run chown root:wheel "$BASE" "$CONTROL"
    run chmod 0755 "$BASE" "$CONTROL"
    # A running watchdog treats a missing window as a reason to close Funnel.
    run rm -f "$CONTROL/WINDOW"
    if [ "$APPLY" = 1 ]; then
        # CLOSED before STATE, so that no moment exists in which the harness is open.
        # KILL, LOCKDOWN and DISABLE markers from earlier runs stay in place.
        printf 'CLOSED\n' >"$BASE/.marker.install"
        mv -f "$BASE/.marker.install" "$CONTROL/CLOSED"
        printf 'kids-harness-control v1\n' >"$BASE/.marker.install"
        mv -f "$BASE/.marker.install" "$CONTROL/STATE"
        say '+ wrote CLOSED and STATE'
    else
        say "would write: $CONTROL/CLOSED and $CONTROL/STATE, keeping existing stop markers"
    fi
}

install_helper() {
    step 'Install the kill-switch helper and its sudoers rule'
    run mkdir -p "$(dirname "$HELPER")"
    place "$SOURCE/helper/com.silex.kidsharness.control" "$HELPER" 0755
    render "$SOURCE/helper/sudoers.kids-harness" "$ROOT/config/sudoers" 0440 root:wheel
    run visudo -cf "$ROOT/config/sudoers"
    run mv -f "$ROOT/config/sudoers" "$SUDOERS"
}

install_daemons() {
    step 'Install LaunchDaemons, disabled until started'
    local name label
    for name in watchdog keycloak broker edge; do
        label="com.silex.kidsharness.$name"
        run plutil -lint "$SOURCE/launchd/$label.plist"
        # The plists use RunAtLoad. Without this a reboot would start them.
        [ "$START" = 1 ] || run launchctl disable "system/$label"
        place "$SOURCE/launchd/$label.plist" "$DAEMONS/$label.plist" 0644
    done
}

start_daemon() {
    local label="com.silex.kidsharness.$1"
    run launchctl enable "system/$label"
    if [ "$APPLY" = 1 ] && launchctl print "system/$label" >/dev/null 2>&1; then
        run launchctl kickstart -k "system/$label"
    else
        run launchctl bootstrap system "$DAEMONS/$label.plist"
    fi
}

# Keycloak's public signing keys are pinned once, over loopback, from its own process.
pin_jwks() {
    local tries=0 file="$ROOT/config/jwks.json"
    [ ! -s "$file" ] || return 0
    say 'waiting for Keycloak on 127.0.0.1:8080'
    until printf 'url = "http://127.0.0.1:8080/%s/realms/silex-kids/protocol/openid-connect/certs"\n' "$PREFIX" |
        curl --noproxy '*' -fsS -m 5 --config - -o "$file.new" 2>/dev/null; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || die "Keycloak did not answer, see $LOGS/keycloak.log"
        sleep 3
    done
    loopback_only 8080 "$BROKER" ||
        die "could not confirm that $BROKER serves port 8080, and on loopback only"
    chown root:wheel "$file.new"
    chmod 0644 "$file.new"
    mv -f "$file.new" "$file"
    say "+ pinned $file"
}

start_services() {
    if [ "$START" = 0 ]; then
        step 'Services are not started. Pass --start-services to start them.'
        return
    fi
    step 'Start services on loopback. Execution stays closed and Funnel stays untouched.'
    start_daemon watchdog
    start_daemon keycloak
    if [ "$APPLY" = 0 ]; then
        say 'would pin the realm signing keys from 127.0.0.1:8080, if not pinned yet'
        start_daemon edge
        say "would start the broker once $PRIVATE/introspection exists"
        start_daemon broker
        return
    fi
    pin_jwks
    start_daemon edge
    if [ -s "$PRIVATE/introspection" ]; then
        start_daemon broker
    else
        say "broker not started: store the introspection secret in $PRIVATE/introspection, then repeat"
    fi
}

FAILED=0
verdict() { # description command...
    local text=$1
    shift
    if "$@" >/dev/null 2>&1; then
        say "PASS $text"
    else
        say "FAIL $text"
        FAILED=1
    fi
}
mode_is() { [ "$(stat -f '%Su:%Lp' "$1")" = "$2" ]; }
# lsof answers "no listener" with exit 1 and silence. Otherwise it must succeed, and apart from
# process and descriptor numbers name nothing but the loopback listener. With an account, only
# its listeners count, and there must be one.
loopback_only() { # port [account]
    local output code=0
    output=$(lsof -nP -iTCP:"$1" -sTCP:LISTEN -Fn ${2:+-a -u "$2"} 2>&1) || code=$?
    [ "$code" != 1 ] || [ -n "$output${2:-}" ] || return 0
    [ "$code" = 0 ] &&
        [ "$(printf '%s\n' "$output" | grep -vxE '[pf][0-9]+' | sort -u)" = "n127.0.0.1:$1" ]
}

verify() {
    step 'Verify'
    if [ "$APPLY" = 0 ]; then
        say 'would check: accounts are not administrators, homes are 0700, control files are root-owned,'
        say 'execution is closed, configuration loads, listeners on 8080, 8443 and 8791 are loopback only'
        return
    fi
    local name port
    for name in $BROKER $WORKERS; do
        verdict "$name is a standard account" not_admin "$name"
        verdict "$name home is private" mode_is "/Users/$name" "$name:700"
    done
    for name in "$BASE" "$CONTROL"; do
        verdict "$name is root-owned" mode_is "$name" root:755
    done
    verdict 'execution is closed' test -e "$CONTROL/CLOSED"
    verdict 'helper is root-owned' mode_is "$HELPER" root:755
    verdict 'sudoers rule is valid' visudo -cf "$SUDOERS"
    verdict 'edge configuration loads as the broker account' \
        sudo -u "$BROKER" sh -c "cd '$ROOT/app' && exec '$ROOT/venv/bin/python' -B -E -s -m dontpanic_orchestrate.muse_broker.live edge --config '$ROOT/config/live.json' --check-config"
    if [ "$START" = 1 ]; then
        verdict 'watchdog is loaded' launchctl print system/com.silex.kidsharness.watchdog
    fi
    for port in 8080 8443 8791; do
        verdict "port $port has no listener beyond loopback" loopback_only "$port"
    done
    [ "$FAILED" = 0 ] || die 'verification failed, execution stays closed'
}

if [ "$APPLY" = 1 ]; then
    say 'APPLY: this run changes the system.'
else
    say 'DRY RUN: nothing is changed. Review the steps, then repeat with --apply.'
fi
check_inputs
close_controls
step 'Create standard accounts without a usable password'
for account in $BROKER $WORKERS; do
    ensure_account "$account"
done
install_code
install_keycloak
pin_identity
install_config
install_helper
install_daemons
start_services
verify
step 'Done'
if [ "$APPLY" = 0 ]; then
    say 'Dry run complete. Nothing was changed.'
else
    say 'Installed. Execution is closed. Next steps: docs/KIDS_HARNESS_LIVE_ROLLOUT.md'
fi

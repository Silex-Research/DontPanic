#!/bin/sh
# Compile only. Owner signing, review and installation are separate actions.
set -eu
umask 077
[ "$#" = 1 ] && [ ! -e "$1" ] && [ ! -L "$1" ] || exit 2
exec /usr/bin/clang -O2 -Wall -Werror -fobjc-arc -framework Foundation -framework Virtualization -target arm64-apple-macos14.0 \
    "$(dirname "$0")/Launcher.m" -o "$1"

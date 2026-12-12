#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
set -eu

if ! command -v python3 >/dev/null 2>&1 || ! python3 -I -B -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "Happy Hare CFS needs Python 3.11 or newer on this host." >&2
    exit 1
fi
root=$(CDPATH='' cd -P -- "$(dirname -- "$0")" && pwd)
exec python3 -E -s -B "$root/tools/installer.py" "$@"

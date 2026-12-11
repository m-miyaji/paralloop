#!/bin/bash
# SPDX-License-Identifier: MIT
# provision.sh — run from the Mac: send the setup bundle to a fresh Buster Pi and run setup_buster.sh.
# usage: system/provision.sh user@host NEWHOSTNAME [--overlay]
#   e.g. system/provision.sh pi@raspberrypi.local player1
#        system/provision.sh pi@raspberrypi.local paralloop --overlay   (distribution image)
# Packages: DEBS=<folder of the offline .deb files with SHA256SUMS>, REPL=<folder of the replacement .debs> (REPL= to skip).
# Does not reboot.
set -euo pipefail
HOST=${1:?usage: provision.sh user@host NEWHOSTNAME}
NEWHOST=${2:?usage: provision.sh user@host NEWHOSTNAME}
REPO=$(cd "$(dirname "$0")/.." && pwd)
DEBS=${DEBS:?set DEBS=<folder of the offline .deb files>}
REPL=${REPL?set REPL=<folder of the replacement .debs> (REPL= to skip)}   # newer base-files / gnupg2 / systemd (GPL sources; REPL= to skip)
APP_PY="paralloop.py media.py messages.py display.py player_omx.py player_mpv.py screen.py role.py sync.py"
REMOTE=/tmp/sp_setup

cd "$REPO"
(cd player && python3 -m py_compile $APP_PY && rm -rf __pycache__)
(cd "$DEBS" && shasum -a 256 -c --quiet SHA256SUMS)
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/debs" "$STAGE/app"
cp system/setup_buster.sh "$STAGE/"
(cd player && cp $APP_PY VERSION paralloop.service "$STAGE/app/")
cp "$DEBS"/*.deb "$DEBS"/SHA256SUMS "$DEBS"/PACKAGES.txt "$STAGE/debs/"
if [ -n "$REPL" ]; then
    (cd "$REPL" && shasum -a 256 -c --quiet SHA256SUMS)
    mkdir -p "$STAGE/debs-replace" && cp "$REPL"/*.deb "$REPL"/SHA256SUMS "$REPL"/PACKAGES.txt "$STAGE/debs-replace/"
fi
echo "bundle: $(du -sh "$STAGE" | cut -f1), $(ls "$STAGE/debs"/*.deb | wc -l | tr -d ' ') debs, paralloop $(cat player/VERSION)"
ssh "$HOST" "rm -rf $REMOTE && mkdir -p $REMOTE"
COPYFILE_DISABLE=1 tar -C "$STAGE" -cf - . | ssh "$HOST" "tar -xf - -C $REMOTE"
ssh "$HOST" "sudo bash $REMOTE/setup_buster.sh $NEWHOST ${3:-}"

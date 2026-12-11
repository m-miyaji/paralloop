#!/bin/bash
# SPDX-License-Identifier: MIT
# provision_pi5.sh — run from the Mac: send the setup bundle to a fresh trixie Pi 5 and run setup_trixie.sh.
# usage: system/provision_pi5.sh user@host NEWHOSTNAME
# Packages: DEBS=<folder of the offline .deb files with SHA256SUMS and PACKAGES.txt ("package version")>.
# The boot-partition files of the original image (cloud-init templates) go along for finalize_trixie.sh:
# ORIG=<folder with user-data.orig, meta-data.orig, network-config.orig>. Does not reboot.
set -euo pipefail
HOST=${1:?usage: provision_pi5.sh user@host NEWHOSTNAME}
NEWHOST=${2:?usage: provision_pi5.sh user@host NEWHOSTNAME}
REPO=$(cd "$(dirname "$0")/.." && pwd)
DEBS=${DEBS:?set DEBS=<folder of the offline .deb files>}
ORIG=${ORIG:?set ORIG=<folder of the original boot-partition files>}
SSH_OPTS=${SSH_OPTS:-}
REMOTE=/tmp/pl_setup
APP_PY="paralloop.py media.py messages.py display.py player_omx.py player_mpv.py screen.py role.py sync.py"

cd "$REPO"
(cd player && python3 -m py_compile $APP_PY && rm -rf __pycache__)
(cd "$DEBS" && shasum -a 256 -c --quiet SHA256SUMS && [ -f PACKAGES.txt ])
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/debs" "$STAGE/app" "$STAGE/bootfs-orig"
cp system/setup_trixie.sh system/finalize_trixie.sh "$STAGE/"
(cd player && cp $APP_PY VERSION paralloop.service "$STAGE/app/")
cp "$DEBS"/*.deb "$DEBS"/SHA256SUMS "$DEBS"/PACKAGES.txt "$STAGE/debs/"
for f in user-data meta-data network-config; do cp "$ORIG/$f.orig" "$STAGE/bootfs-orig/$f"; done
echo "bundle: $(du -sh "$STAGE" | cut -f1), $(ls "$STAGE/debs"/*.deb | wc -l | tr -d ' ') debs, paralloop $(cat player/VERSION)"
ssh $SSH_OPTS "$HOST" "rm -rf $REMOTE && mkdir -p $REMOTE"
COPYFILE_DISABLE=1 tar -C "$STAGE" -cf - . | ssh $SSH_OPTS "$HOST" "tar -xf - -C $REMOTE"
ssh $SSH_OPTS "$HOST" "sudo bash $REMOTE/setup_trixie.sh $NEWHOST"

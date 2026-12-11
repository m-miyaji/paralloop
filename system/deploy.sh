#!/bin/bash
# SPDX-License-Identifier: MIT
# Copy paralloop to the Pi's /opt/paralloop/ and install the systemd unit (not enabled here).
# usage: system/deploy.sh user@host   (e.g. pi@paralloop.local)
set -euo pipefail
HOST=${1:?usage: system/deploy.sh user@host  (e.g. pi@paralloop.local)}
DEST=/opt/paralloop
cd "$(dirname "$0")/../player"
PY=(paralloop.py media.py messages.py display.py player_omx.py player_mpv.py screen.py role.py sync.py)
python3 -m py_compile "${PY[@]}" && rm -rf __pycache__
COPYFILE_DISABLE=1 tar -cf - "${PY[@]}" VERSION paralloop.service | ssh "$HOST" "set -e
sudo mkdir -p $DEST && sudo tar -xf - -C $DEST --no-same-owner
sudo chown -R root:root $DEST && sudo chmod 755 $DEST/paralloop.py
cd $DEST && sudo python3 -m py_compile ${PY[*]} && sudo rm -rf __pycache__
sudo install -m 644 $DEST/paralloop.service /etc/systemd/system/paralloop.service && sudo rm $DEST/paralloop.service
sudo systemctl daemon-reload
ls -l $DEST; echo \"deployed \$(cat VERSION) to $HOST:$DEST (unit: \$(systemctl is-enabled paralloop.service 2>&1))\""

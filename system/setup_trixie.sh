#!/bin/bash
# SPDX-License-Identifier: MIT
# setup_trixie.sh — make a Raspberry Pi OS Lite 64-bit (trixie, 2026-10-06) Pi 5 into a paralloop unit.
# Same package set as the tested development unit (2026-12-07): mpv, overlayroot, socat and their
# dependencies (268 .deb, installed offline with dpkg; no apt update / upgrade).
#
# Runs ON THE PI as root, from a bundle made by provision_pi5.sh:
#   <bundle>/setup_trixie.sh
#   <bundle>/debs/*.deb, SHA256SUMS, PACKAGES.txt ("package version" per line)
#   <bundle>/app/{paralloop.py,...,VERSION,paralloop.service}
# usage: sudo ./setup_trixie.sh HOSTNAME
# Does not reboot and does not turn the overlay on (finalize_trixie.sh does). Safe to run again.
set -euo pipefail

NEWHOST=${1:?usage: setup_trixie.sh HOSTNAME}
BUNDLE=$(cd "$(dirname "$0")" && pwd)
LOG=/var/log/paralloop-setup.log
APP_DIR=/opt/paralloop
APP_PY="paralloop.py media.py messages.py display.py player_omx.py player_mpv.py screen.py role.py sync.py"
MANUAL_PKGS="mpv overlayroot socat"      # as on the tested unit (socat: test tool for mpv IPC, kept like the tested unit)

exec > >(tee -a "$LOG") 2>&1
step() { echo; echo "=== $*"; }
die()  { echo "ERROR: $*"; exit 1; }

step "0. checks ($(date -u +%FT%TZ))"
[ "$(id -u)" = 0 ] || die "run as root"
grep -q "Raspberry Pi reference 2026-10-06" /boot/firmware/issue.txt || die "/boot/firmware/issue.txt is not 2026-10-06"
grep -q 'VERSION_CODENAME=trixie' /etc/os-release || die "not trixie"
MODEL=$(tr -d '\0' < /proc/device-tree/model); echo "model: $MODEL"
case "$MODEL" in "Raspberry Pi 5"*) ;; *) echo "WARNING: not a Pi 5";; esac
grep -q "overlayroot=tmpfs" /proc/cmdline && die "the overlay is active now: changes would be lost"
for f in $APP_PY VERSION paralloop.service; do [ -f "$BUNDLE/app/$f" ] || die "missing $BUNDLE/app/$f"; done

step "1. hostname -> $NEWHOST"
[ "$(cat /etc/hostname)" = "$NEWHOST" ] || raspi-config nonint do_hostname "$NEWHOST"
echo "/etc/hostname: $(cat /etc/hostname)"; grep '^127.0.1.1' /etc/hosts

step "2. packages from $BUNDLE/debs (offline, dpkg -i)"
cd "$BUNDLE/debs"
sha256sum --quiet -c SHA256SUMS || die "checksum mismatch in debs/"
before=$(dpkg-query -W -f='${Package} ${Version}\n' | sort)
todo=()
while read -r p v; do
    st=$(dpkg-query -W -f='${Status}|${Version}' "$p" 2>/dev/null || true)
    case "$st" in
        "install ok installed|$v") ;;
        "install ok installed|"*) die "$p is installed as ${st#*|}, the bundle has $v (would change a base package)" ;;
        *) f=$(ls "${p}"_*.deb | while read -r x; do [ "$(dpkg-deb -f "$x" Package)" = "$p" ] && echo "$x"; done | head -1)
           [ -n "$f" ] || die "no deb for $p"; todo+=("$f") ;;
    esac
done < PACKAGES.txt
echo "to install: ${#todo[@]} of $(wc -l < PACKAGES.txt)"
[ "${#todo[@]}" -gt 0 ] && dpkg -i "${todo[@]}"
dpkg --audit || true
while read -r p v; do
    [ "$(dpkg-query -W -f='${Status}|${Version}' "$p")" = "install ok installed|$v" ] || die "$p is not $v"
done < PACKAGES.txt
changed=$(comm -23 <(echo "$before") <(dpkg-query -W -f='${Package} ${Version}\n' | sort) | cut -d' ' -f1)
[ -z "$changed" ] || die "base packages changed: $changed"
cut -d' ' -f1 PACKAGES.txt | grep -vxF -f <(tr ' ' '\n' <<< "$MANUAL_PKGS") | xargs apt-mark auto >/dev/null
apt-mark manual $MANUAL_PKGS >/dev/null
echo "mpv $(dpkg-query -W -f='${Version}' mpv), overlayroot $(dpkg-query -W -f='${Version}' overlayroot)"
cd "$BUNDLE"

step "3. sshswitch: with a read-only /boot/firmware it could not remove the ssh file and stopped before"
# turning SSH on (set -e). Same behaviour as on the 3B+ image instead: the file present -> SSH on at that
# boot (the overlay forgets it); remove the file -> SSH stays off.
mkdir -p /etc/systemd/system/sshswitch.service.d
cat > /etc/systemd/system/sshswitch.service.d/paralloop.conf <<'EOT'
[Service]
# paralloop: /boot/firmware is read-only; keep the ssh file (remove it on a computer to turn SSH off again)
ExecStart=
ExecStart=/bin/sh -c 'FW=$(/usr/lib/raspberrypi-sys-mods/get_fw_loc) || exit 0; for f in "$FW/ssh" "$FW/ssh.txt"; do [ -e "$f" ] && exec systemctl enable --now --no-block ssh; done; exit 0'
EOT
cat /etc/systemd/system/sshswitch.service.d/paralloop.conf

step "4. paralloop -> $APP_DIR, enable paralloop.service"
mkdir -p "$APP_DIR"
for f in $APP_PY VERSION; do install -o root -g root -m 644 "$BUNDLE/app/$f" "$APP_DIR"/; done
chmod 755 "$APP_DIR"/paralloop.py
install -o root -g root -m 644 "$BUNDLE"/app/paralloop.service /etc/systemd/system/paralloop.service
(cd "$APP_DIR" && python3 -m py_compile $APP_PY && rm -rf __pycache__)
systemctl daemon-reload
systemctl enable paralloop.service
echo "paralloop $(cat $APP_DIR/VERSION): $(systemctl is-enabled paralloop)"

step "done (log: $LOG). Next: finalize_trixie.sh"

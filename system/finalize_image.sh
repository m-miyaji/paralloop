#!/bin/bash
# SPDX-License-Identifier: MIT
# finalize_image.sh — last step before reading the SD card into the distribution image.
# Runs ON THE WORK PI as root, after `setup_buster.sh paralloop` (without --overlay).
# Removes development traces and per-unit values, disables SSH, sets the pi password,
# sets VERSION, turns the overlay on, and powers off. After this, do NOT boot the card again
# before reading it (docs/image_plan.md).
#
# usage: sudo ./finalize_image.sh VERSION PASSWORD
set -euo pipefail
VER=${1:?usage: finalize_image.sh VERSION PASSWORD}
PASS=${2:?usage: finalize_image.sh VERSION PASSWORD}
APP_DIR=/opt/paralloop
step() { echo; echo "=== $*"; }
die()  { echo "ERROR: $*"; exit 1; }

step "0. checks"
[ "$(id -u)" = 0 ] || die "run as root"
grep -q "boot=overlay" /proc/cmdline && die "the overlay is active: run this with the overlay off"
[ "$(cat /etc/hostname)" = paralloop ] || die "hostname is $(cat /etc/hostname), expected paralloop"
[ -f "$APP_DIR/paralloop.py" ] || die "paralloop is not installed"
systemctl is-enabled paralloop >/dev/null || die "paralloop.service is not enabled"
if findmnt -n -o OPTIONS /boot | grep -q '^ro'; then mount -o remount,rw /boot; fi

step "1. VERSION -> $VER"
echo "$VER" > "$APP_DIR/VERSION"
cat "$APP_DIR/VERSION"

step "2. pi password"
echo "pi:$PASS" | chpasswd
echo "set"

step "3. SSH off"
systemctl disable ssh 2>&1 | grep -vE "^perl: warning|^\s+(LANGUAGE|LC_ALL|LC_CTYPE|LANG) =|are supported and installed" || true
rm -f /boot/ssh /boot/ssh.txt
echo "ssh: $(systemctl is-enabled ssh 2>&1)"

step "3b. SSH host keys: made when SSH starts (maintenance: /boot/ssh -> sshswitch), not stored in the image"
# The keys are removed below (all units must not share them). Without this, SSH turned on by sshswitch could not
# start (sshd -t fails with no host keys; found 2026-12-07). With the overlay they are made in RAM at each such boot.
mkdir -p /etc/systemd/system/ssh.service.d
cat > /etc/systemd/system/ssh.service.d/paralloop-hostkeys.conf <<'EOT'
[Service]
# paralloop: the image carries no SSH host keys; make the missing ones when SSH starts
ExecStartPre=
ExecStartPre=/usr/bin/ssh-keygen -A
ExecStartPre=/usr/sbin/sshd -t
EOT
cat /etc/systemd/system/ssh.service.d/paralloop-hostkeys.conf

step "4. per-unit values (re-created at boot; with the overlay, at every boot)"
: > /etc/machine-id                                  # empty: systemd makes one at boot
rm -f /var/lib/dbus/machine-id && ln -s /etc/machine-id /var/lib/dbus/machine-id
rm -f /var/lib/dhcpcd5/duid /var/lib/dhcpcd5/secret /var/lib/dhcpcd5/*.lease /var/lib/dhcpcd5/*.lease6
rm -f /etc/ssh/ssh_host_*
rm -f /var/lib/systemd/random-seed
ls -la /etc/machine-id /var/lib/dhcpcd5/ /etc/ssh/ | grep -vE "moduli|ssh_config|sshd_config|^total|^d"

step "5. development traces"
rm -rf /home/pi/.ssh /home/pi/.gnupg /home/pi/.bash_history /root/.bash_history /home/pi/.python_history /root/.python_history
rm -rf /tmp/* /tmp/.[!.]* 2>/dev/null || true
rm -rf /var/cache/apt/*.bin /var/cache/apt/archives/*.deb /var/lib/apt/lists/*
journalctl --rotate >/dev/null 2>&1 || true
journalctl --vacuum-time=1s >/dev/null 2>&1 || true
find /var/log -type f -delete
rm -f /boot/*.orig-setup /etc/apt/sources.list.orig-setup
rm -rf "$APP_DIR/__pycache__"                       # made when the work Pi played; Python re-makes it in RAM
echo "home: $(ls -A /home/pi | tr '\n' ' ')"
echo "/var/log files: $(find /var/log -type f | wc -l)"

step "6. overlay on (read-only root, read-only /boot)"
raspi-config nonint do_overlayfs 0 </dev/null || true
grep -q "boot=overlay" /boot/cmdline.txt || die "boot=overlay is not in cmdline.txt"
[ "$(wc -l < /boot/cmdline.txt)" = 1 ] || die "cmdline.txt is not one line"
grep -q "^initramfs initrd.img-.*-overlay" /boot/config.txt || die "no initramfs line"
grep /boot /etc/fstab | grep -q "defaults.*,ro " || die "/boot is not read-only in fstab"
cat /boot/cmdline.txt
rm -rf /tmp/* 2>/dev/null || true
find /var/log -type f -delete

step "7. sync and power off (do not boot this card again before reading it)"
sync
sleep 2
systemctl poweroff

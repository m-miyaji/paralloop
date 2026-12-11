#!/bin/bash
# SPDX-License-Identifier: MIT
# finalize_trixie.sh — last step before reading a Pi 5 (trixie) work card into the distribution image.
# Runs ON THE WORK PI as root, after setup_trixie.sh paralloop. Like finalize_image.sh (3B+), plus:
# cloud-init (used only to make the work card) is turned off and its boot-partition files are put back,
# and NetworkManager's per-unit state is removed.
#
# usage: sudo ./finalize_trixie.sh VERSION PASSWORD BOOTFS_ORIG_DIR [--for-network-dump]
#   BOOTFS_ORIG_DIR: user-data, meta-data, network-config as shipped in the 2026-10-06 image
#   --for-network-dump: keep /home/pi/.ssh and put /boot/firmware/ssh, then REBOOT (overlay on): the card can be
#     read over SSH from the read-only lower layer. Remove both from the image afterwards (finalize_pi5_offline.sh).
#   Without it: SSH off, keys removed, power off (read the card in a card reader).
set -euo pipefail
VER=${1:?usage}; PASS=${2:?usage}; ORIG=${3:?usage}; DUMP=no
[ "${4:-}" = "--for-network-dump" ] && DUMP=yes
APP_DIR=/opt/paralloop
FW=/boot/firmware
step() { echo; echo "=== $*"; }
die()  { echo "ERROR: $*"; exit 1; }

step "0. checks"
[ "$(id -u)" = 0 ] || die "run as root"
grep -q "overlayroot=tmpfs" /proc/cmdline && die "the overlay is active: run this with the overlay off"
[ "$(cat /etc/hostname)" = paralloop ] || die "hostname is $(cat /etc/hostname), expected paralloop"
[ -f "$APP_DIR/paralloop.py" ] && systemctl is-enabled paralloop >/dev/null || die "paralloop is not installed/enabled"
for f in user-data meta-data network-config; do [ -f "$ORIG/$f" ] || die "missing $ORIG/$f"; done
dpkg-query -W -f='${Status}' overlayroot | grep -q "install ok installed" || die "overlayroot is not installed"
findmnt -n -o OPTIONS $FW | grep -q '^ro' && mount -o remount,rw $FW

step "1. VERSION -> $VER"
echo "$VER" > "$APP_DIR/VERSION"; cat "$APP_DIR/VERSION"

step "2. pi password"
echo "pi:$PASS" | chpasswd; echo set

step "3. SSH: off; host keys are made when SSH starts (maintenance: $FW/ssh -> sshswitch)"
mkdir -p /etc/systemd/system/ssh.service.d
cat > /etc/systemd/system/ssh.service.d/paralloop-hostkeys.conf <<'EOT'
[Service]
# paralloop: the image carries no SSH host keys; make the missing ones when SSH starts
ExecStartPre=
ExecStartPre=/usr/bin/ssh-keygen -A
ExecStartPre=/usr/sbin/sshd -t
EOT
systemctl disable ssh.service 2>&1 | tail -2 || true
systemctl disable ssh.socket >/dev/null 2>&1 || true
systemctl disable regenerate_ssh_host_keys.service >/dev/null 2>&1 || true
echo "ssh: $(systemctl is-enabled ssh 2>&1), regenerate_ssh_host_keys: $(systemctl is-enabled regenerate_ssh_host_keys 2>&1)"

step "3b. wired network that also works without a router (v0.2.1)"
# NetworkManager's automatic "Wired connection 1" gets no IPv4 address without a DHCP server, so the players could not
# broadcast to each other on a plain switch or a direct cable. This connection replaces it for eth0:
# DHCP when there is one, else a link-local address (link-local=4: fallback, NM 1.52+); route1 sends 255.255.255.255
# out of eth0; route2 (default via eth0, metric 1000) lets broadcasts from players with another kind of address pass
# the reverse-path check (rp_filter=2). With DHCP, the router's default route (metric 100) still wins.
# dhcp-timeout infinity: with the default 45 s NetworkManager fails the connection at each DHCP timeout (the link-local
# address goes too) and after 4 tries waits 5 minutes: the players lost each other (found in the v0.2.1 test).
cat > /etc/NetworkManager/system-connections/paralloop-eth0.nmconnection <<'EOT'
# paralloop: wired network that also works without a router (no DHCP server).
# DHCP when there is one; otherwise a link-local address (169.254.x.x) after about 2 s (link-local=4: fallback, NM 1.52+).
# The players find each other by UDP broadcast to 255.255.255.255: route1 sends it out of eth0 even without DHCP,
# route2 (default via eth0, low priority) lets broadcasts from players with another kind of address pass the
# reverse-path check (rp_filter=2). With DHCP, the router's default route (metric 100) is used as before.
# dhcp-timeout: keep asking for DHCP for ever; with the default (45 s) NetworkManager drops the connection (and the
# link-local address) each time DHCP times out, and after 4 tries pauses for 5 minutes.
[connection]
id=paralloop-eth0
uuid=172dd15d-8dd1-4c67-aa07-61521f627abd
type=ethernet
interface-name=eth0

[ethernet]

[ipv4]
dhcp-timeout=2147483647
link-local=4
method=auto
route1=255.255.255.255/32
route2=0.0.0.0/0,0.0.0.0,1000

[ipv6]
addr-gen-mode=default
method=auto

[proxy]
EOT
chmod 600 /etc/NetworkManager/system-connections/paralloop-eth0.nmconnection
ls -l /etc/NetworkManager/system-connections/

step "4. cloud-init off, its boot files put back"
for f in user-data meta-data network-config; do install -m 755 "$ORIG/$f" "$FW/$f"; done
touch /etc/cloud/cloud-init.disabled
rm -rf /var/lib/cloud/*
# cloud-init wrote /etc/hosts (manage_etc_hosts, with the work card's host name): back to the plain Raspberry Pi OS form
printf '127.0.0.1\tlocalhost\n::1\t\tlocalhost ip6-localhost ip6-loopback\nff02::1\t\tip6-allnodes\nff02::2\t\tip6-allrouters\n\n127.0.1.1\t%s\n' \
    "$(cat /etc/hostname)" > /etc/hosts
cat /etc/hosts
ls -la $FW/user-data $FW/meta-data $FW/network-config /etc/cloud/cloud-init.disabled

step "5. per-unit values (re-created at boot; with the overlay, at every boot)"
: > /etc/machine-id
[ -e /var/lib/dbus/machine-id ] && { rm -f /var/lib/dbus/machine-id; ln -s /etc/machine-id /var/lib/dbus/machine-id; }
rm -f /etc/ssh/ssh_host_*
rm -f /var/lib/systemd/random-seed /var/lib/systemd/credential.secret
rm -f /var/lib/NetworkManager/secret_key /var/lib/NetworkManager/NetworkManager.state \
      /var/lib/NetworkManager/timestamps /var/lib/NetworkManager/*.lease /var/lib/NetworkManager/seen-bssids
rm -rf /var/lib/NetworkManager/internal-* 2>/dev/null || true
ls -la /etc/machine-id; ls /etc/ssh | grep host_ || echo "no host keys"; ls -A /var/lib/NetworkManager

step "6. development traces"
if [ "$DUMP" = yes ]; then
    rm -rf /home/pi/.gnupg /home/pi/.bash_history /root/.bash_history /home/pi/.python_history /root/.python_history
    echo "kept /home/pi/.ssh for the network dump (remove it from the image afterwards)"
else
    rm -rf /home/pi/.ssh /home/pi/.gnupg /home/pi/.bash_history /root/.bash_history /home/pi/.python_history /root/.python_history
fi
rm -rf /tmp/* /tmp/.[!.]* /var/tmp/* 2>/dev/null || true
rm -rf /root/.cache /root/.config            # mpv's shader cache and pulse runtime link (named after the machine-id)
rm -rf /var/cache/apt/*.bin /var/cache/apt/archives/*.deb /var/lib/apt/lists/*
journalctl --rotate >/dev/null 2>&1 || true
journalctl --vacuum-time=1s >/dev/null 2>&1 || true
find /var/log -type f -delete
rm -rf "$APP_DIR/__pycache__"
rm -f $FW/ssh $FW/ssh.txt
echo "home: $(ls -A /home/pi | tr '\n' ' ')"; echo "/var/log files: $(find /var/log -type f | wc -l)"

step "7. overlay on (read-only root in RAM, read-only $FW)"
raspi-config nonint do_overlayfs 0 </dev/null || true
grep -q "overlayroot=tmpfs" $FW/cmdline.txt || die "overlayroot=tmpfs is not in cmdline.txt"
[ "$(wc -l < $FW/cmdline.txt)" = 1 ] || die "cmdline.txt is not one line"
grep "$FW" /etc/fstab | grep -q "defaults,ro" || die "$FW is not read-only in fstab"
cat $FW/cmdline.txt; grep "$FW" /etc/fstab

if [ "$DUMP" = yes ]; then
    step "8. network dump mode: $FW/ssh in place, reboot into the overlay"
    touch $FW/ssh
    rm -rf /tmp/* 2>/dev/null || true; find /var/log -type f -delete
    sync; sleep 2; systemctl reboot
else
    step "8. sync and power off (do not boot this card again before reading it)"
    rm -rf /tmp/* 2>/dev/null || true; find /var/log -type f -delete
    sync; sleep 2; systemctl poweroff
fi

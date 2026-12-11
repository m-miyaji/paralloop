#!/bin/bash
# SPDX-License-Identifier: MIT
# setup_buster.sh — make a fresh 2022-01-28-raspios-buster-armhf-lite into a paralloop unit.
# Reproduces every change made by hand on the first unit.
#
# Runs ON THE PI as root, from a bundle directory made by provision.sh:
#   <bundle>/setup_buster.sh
#   <bundle>/debs/*.deb, SHA256SUMS, PACKAGES.txt   (offline packages; no internet sources are used)
#   <bundle>/debs-replace/*.deb, SHA256SUMS, PACKAGES.txt (newer versions of base-files, gnupg2, systemd: their exact
#        old sources are no longer published, so the image carries versions whose sources are; 2026-12-07)
#   <bundle>/app/{paralloop.py,media.py,messages.py,display.py,player_omx.py,player_mpv.py,screen.py,role.py,sync.py,
#        VERSION,paralloop.service}
#
# usage: sudo ./setup_buster.sh HOSTNAME [--overlay]
#   --overlay  last step: read-only root (overlay file system in RAM) and read-only /boot,
#              via raspi-config. After the reboot nothing is written to the SD card.
#              (to turn it off for development: sudo raspi-config nonint do_overlayfs 1, then reboot)
# Does not reboot. Stops at the first error. Safe to run again (each step checks first).
set -euo pipefail

NEWHOST=${1:?usage: setup_buster.sh HOSTNAME [--overlay]}
OVERLAY=no
[ "${2:-}" = "--overlay" ] && OVERLAY=yes
BUNDLE=$(cd "$(dirname "$0")" && pwd)
LOG=/var/log/paralloop-setup.log
STAMP=orig-setup                       # backups: <file>.orig-setup (kept if already there)
APP_DIR=/opt/paralloop
MANUAL_PKGS="omxplayer python3-dbus"   # the two packages asked for; the rest are dependencies
APP_PY="paralloop.py media.py messages.py display.py player_omx.py player_mpv.py screen.py role.py sync.py"
# development tools are not used on the unit (no compiling there); removing them also shrinks the GPL sources to ship
PURGE_PKGS="build-essential gcc g++ cpp gcc-8 g++-8 cpp-8 libgcc-8-dev libstdc++-8-dev libasan5 libubsan1 libcc1-0
 libisl19 libmpc3 libmpfr6 binutils binutils-arm-linux-gnueabihf binutils-common libbinutils gdb
 gcc-4.9-base gcc-5-base gcc-6-base gcc-7-base libc6-dev libc-dev-bin libc6-dbg dpkg-dev libdpkg-perl make
 libfreetype6-dev libpng-dev zlib1g-dev pkg-config rpi-eeprom rpi-update"
DISABLE_UNITS="getty@tty1 hciuart bluetooth wpa_supplicant dphys-swapfile"
CONFIG_LINES="gpu_mem=128 dtoverlay=disable-bt dtoverlay=disable-wifi hdmi_force_hotplug=1 disable_overscan=1"
CMDLINE_DROP="quiet logo.nologo"
CMDLINE_ADD="loglevel=3 vt.global_cursor_default=0 consoleblank=0"

exec > >(tee -a "$LOG") 2>&1
step() { echo; echo "=== $*"; }
die()  { echo "ERROR: $*"; exit 1; }
backup() { [ -e "$1.$STAMP" ] || cp -p "$1" "$1.$STAMP"; }

step "0. checks ($(date -u +%FT%TZ))"
[ "$(id -u)" = 0 ] || die "run as root"
grep -q "Raspberry Pi reference 2022-01-28" /boot/issue.txt || die "/boot/issue.txt is not 2022-01-28"
grep -q 'VERSION_CODENAME=buster' /etc/os-release || die "not buster"
MODEL=$(tr -d '\0' < /proc/device-tree/model); echo "model: $MODEL"
case "$MODEL" in "Raspberry Pi 3 Model B Plus"*|"Raspberry Pi 3 Model A Plus"*) ;; *) echo "WARNING: not a 3B+/3A+";; esac
grep -q 'init=/usr/lib/raspi-config/init_resize.sh' /boot/cmdline.txt && die "first boot (partition resize) has not finished yet"
grep -q "boot=overlay" /proc/cmdline && die "the overlay is active now: changes would be lost at the next boot. Turn it off first (sudo raspi-config nonint do_overlayfs 1, then reboot)"
BOOT_WAS_RO=no
if findmnt -n -o OPTIONS /boot | grep -q '^ro'; then        # /boot is read-only (set up with --overlay before)
    mount -o remount,rw /boot || die "cannot remount /boot read-write"
    BOOT_WAS_RO=yes
    echo "/boot was read-only: remounted read-write for the setup"
fi
for f in $APP_PY VERSION paralloop.service; do
    [ -f "$BUNDLE/app/$f" ] || die "missing $BUNDLE/app/$f"
done

step "1. hostname -> $NEWHOST"
if [ "$(cat /etc/hostname)" != "$NEWHOST" ]; then
    raspi-config nonint do_hostname "$NEWHOST"     # writes /etc/hostname and the 127.0.1.1 line of /etc/hosts
fi
echo "/etc/hostname: $(cat /etc/hostname)"; grep '^127.0.1.1' /etc/hosts

step "2. /etc/apt/sources.list -> legacy.raspbian.org (raspbian.raspberrypi.org buster returns 404)"
backup /etc/apt/sources.list
sed -i 's#^deb http://raspbian.raspberrypi.org/raspbian/ buster#deb http://legacy.raspbian.org/raspbian/ buster#' /etc/apt/sources.list
diff "/etc/apt/sources.list.$STAMP" /etc/apt/sources.list || true

step "3. packages from $BUNDLE/debs (offline, dpkg -i; no apt update / upgrade)"
cd "$BUNDLE/debs"
sha256sum --quiet -c SHA256SUMS || die "checksum mismatch in debs/"
todo=(); differ=0
for f in *.deb; do                       # package/version read from each .deb (file names encode ':' as %3a)
    p=$(dpkg-deb -f "$f" Package); v=$(dpkg-deb -f "$f" Version)
    grep -qxF "$p $v $(dpkg-deb -f "$f" Architecture)" PACKAGES.txt || die "$f ($p $v) is not listed in PACKAGES.txt"
    st=$(dpkg-query -W -f='${Status}|${Version}' "$p" 2>/dev/null || true)
    case "$st" in
        "install ok installed|$v") ;;                                    # already there, same version
        "install ok installed|"*) echo "DIFFERENT VERSION INSTALLED: $p ${st#*|} (deb $v)"; differ=1 ;;
        *) todo+=("$f") ;;
    esac
done
[ "$differ" = 0 ] || die "would change an installed package; stopping"
echo "to install: ${#todo[@]} of $(ls *.deb | wc -l)"
if [ "${#todo[@]}" -gt 0 ]; then
    dpkg -i "${todo[@]}"
fi
dpkg --audit || true
missing=0
while read -r p v a; do
    [ "$(dpkg-query -W -f='${Status}|${Version}' "$p" 2>/dev/null)" = "install ok installed|$v" ] \
        || { echo "NOT INSTALLED: $p $v"; missing=1; }
done < PACKAGES.txt
[ "$missing" = 0 ] || die "some packages could not be installed from the debs"
cut -d' ' -f1 PACKAGES.txt | grep -vxF -f <(tr ' ' '\n' <<< "$MANUAL_PKGS") | xargs apt-mark auto >/dev/null
echo "installed: omxplayer $(dpkg-query -W -f='${Version}' omxplayer), python3-dbus $(dpkg-query -W -f='${Version}' python3-dbus)"

step "3b. replace base-files, gnupg2, systemd with the versions whose sources are published ($BUNDLE/debs-replace)"
if [ -d "$BUNDLE/debs-replace" ]; then
    cd "$BUNDLE/debs-replace"
    sha256sum --quiet -c SHA256SUMS || die "checksum mismatch in debs-replace/"
    before=$(dpkg-query -W -f='${Package} ${Version}\n' | sort)
    todo=()
    while read -r p v a; do
        f=$(ls ${p}_*_${a}.deb 2>/dev/null | head -1); [ -n "$f" ] || die "no deb for $p"
        [ "$(dpkg-deb -f "$f" Version)" = "$v" ] || die "$f is not $v"
        st=$(dpkg-query -W -f='${Status}|${Version}' "$p" 2>/dev/null || true)
        case "$st" in
            "install ok installed|$v") ;;
            "install ok installed|"*) echo "$p: ${st#*|} -> $v"; todo+=("$f") ;;
            *) die "$p is not installed (only replacing installed packages)" ;;
        esac
    done < PACKAGES.txt
    [ "${#todo[@]}" -gt 0 ] && dpkg -i "${todo[@]}"
    dpkg --audit || true
    while read -r p v a; do
        [ "$(dpkg-query -W -f='${Status}|${Version}' "$p")" = "install ok installed|$v" ] || die "$p is not $v after the replacement"
    done < PACKAGES.txt
    changed=$(comm -13 <(echo "$before") <(dpkg-query -W -f='${Package} ${Version}\n' | sort) | cut -d' ' -f1 \
              | grep -vxF -f <(cut -d' ' -f1 PACKAGES.txt) || true)
    [ -z "$changed" ] || die "other packages changed: $changed"
    echo "replaced: $(cut -d' ' -f1 PACKAGES.txt | tr '\n' ' ')"
    cd "$BUNDLE"
else
    echo "no debs-replace/ in the bundle: skipped"
fi

step "3c. remove development tools ($(echo $PURGE_PKGS | wc -w) packages if installed)"
present=$(for p in $PURGE_PKGS; do dpkg-query -W -f='${Status}|${Package}\n' "$p" 2>/dev/null; done | sed -n 's/^install ok installed|//p' | tr '\n' ' ')
if [ -n "$present" ]; then
    sim=$(apt-get -s purge $present | sed -n 's/^Purg \([^ ]*\).*/\1/p' | sort)
    extra=$(comm -23 <(echo "$sim") <(tr ' ' '\n' <<< "$PURGE_PKGS" | sort) || true)
    [ -z "$extra" ] || die "removing them would also remove: $extra"
    apt-get purge -y $present
    left=$(apt-get -s autoremove | sed -n 's/^Remv \([^ ]*\).*/\1/p' | tr '\n' ' ')
    echo "no longer needed (left installed, listed only): ${left:-none}"
fi
for p in omxplayer python3 python3-dbus libgcc1 libstdc++6 gcc-8-base; do
    dpkg-query -W -f='${Status}' "$p" | grep -q "install ok installed" || die "$p is missing after the removal"
done

step "4. /boot/config.txt ([all]: $CONFIG_LINES)"
backup /boot/config.txt
last=$(grep -E '^\s*\[' /boot/config.txt | tail -1 | tr -d '[:space:]')
[ "$last" = "[all]" ] || die "last section of config.txt is '$last', expected [all]"
for l in $CONFIG_LINES; do grep -qxF "$l" /boot/config.txt || echo "$l" >> /boot/config.txt; done
sed -i '/^disable_splash=1$/d' /boot/config.txt
diff "/boot/config.txt.$STAMP" /boot/config.txt || true

step "5. /boot/cmdline.txt (console=tty1, drop: $CMDLINE_DROP, add: $CMDLINE_ADD; one line)"
backup /boot/cmdline.txt
[ "$(wc -l < /boot/cmdline.txt)" -le 1 ] || die "cmdline.txt has more than one line"
new=$(python3 - "$CMDLINE_DROP" "$CMDLINE_ADD" <<'EOF'
import sys
drop, add = sys.argv[1].split(), sys.argv[2].split()
toks = open('/boot/cmdline.txt').read().split()
toks = ['console=tty1' if t.startswith('console=tty') else t for t in toks]
toks = [t for t in toks if t not in drop]
for a in add:
    key = a.split('=')[0]
    toks = [t for t in toks if t.split('=')[0] != key] + [a]
print(' '.join(toks))
EOF
)
printf '%s\n' "$new" > /boot/cmdline.txt
[ "$(wc -l < /boot/cmdline.txt)" = 1 ] || die "cmdline.txt is not one line"
cat /boot/cmdline.txt
diff "/boot/cmdline.txt.$STAMP" /boot/cmdline.txt || true

step "6. disable: $DISABLE_UNITS"
systemctl disable $DISABLE_UNITS 2>&1 | grep -v '^perl: warning' | grep -vE '^\s+(LANGUAGE|LC_ALL|LC_CTYPE|LANG) =|are supported and installed|^\s*$' || true
for u in $DISABLE_UNITS; do echo "$u: $(systemctl is-enabled "$u" 2>&1)"; done
# no swap file: with the overlay it would be copied into RAM (100 MB) and could not be used anyway
if [ -e /var/swap ]; then
    dphys-swapfile swapoff 2>/dev/null || true
    dphys-swapfile uninstall
fi
echo "swap file: $([ -e /var/swap ] && echo present || echo none)"

step "7. paralloop -> $APP_DIR, enable paralloop.service"
# development units set up before the rename (2026-11-29): remove the old "syncplayer"
if [ -e /etc/systemd/system/syncplayer.service ] || [ -d /opt/syncplayer ]; then
    systemctl disable --now syncplayer.service 2>/dev/null || true
    rm -f /etc/systemd/system/syncplayer.service
    rm -rf /opt/syncplayer
    echo "removed the old syncplayer service and /opt/syncplayer"
fi
mkdir -p "$APP_DIR"
for f in $APP_PY VERSION; do install -o root -g root -m 644 "$BUNDLE/app/$f" "$APP_DIR"/; done
chmod 755 "$APP_DIR"/paralloop.py
install -o root -g root -m 644 "$BUNDLE"/app/paralloop.service /etc/systemd/system/paralloop.service
(cd "$APP_DIR" && python3 -m py_compile $APP_PY && rm -rf __pycache__)
systemctl daemon-reload
systemctl enable paralloop.service
echo "paralloop $(cat $APP_DIR/VERSION): $(systemctl is-enabled paralloop)"

if [ "$OVERLAY" = yes ]; then
    step "8. overlay: read-only root (RAM overlay) and read-only /boot (raspi-config)"
    if grep -q "boot=overlay" /boot/cmdline.txt; then
        echo "already enabled in /boot/cmdline.txt"
    else
        is_kernel=$(uname -r)
        [ -d "/lib/modules/$is_kernel" ] || die "no modules for the running kernel $is_kernel"
        # nonint: 0 = enable. stdin from /dev/null so that its final whiptail message cannot wait for a key.
        raspi-config nonint do_overlayfs 0 </dev/null || true
    fi
    grep -q "boot=overlay" /boot/cmdline.txt || die "boot=overlay is not in cmdline.txt"
    [ "$(wc -l < /boot/cmdline.txt)" = 1 ] || die "cmdline.txt is not one line"
    initrd=$(sed -n 's/^initramfs \(initrd\.img-.*-overlay\).*/\1/p' /boot/config.txt)
    [ -n "$initrd" ] && [ -f "/boot/$initrd" ] || die "initramfs line / file missing"
    grep /boot /etc/fstab | grep -q "defaults.*,ro " || die "/boot is not read-only in /etc/fstab"
    echo "cmdline.txt: $(cat /boot/cmdline.txt)"
    echo "config.txt:  initramfs $initrd ($(du -h "/boot/$initrd" | cut -f1))"
    echo "fstab:       $(grep /boot /etc/fstab)"
    echo "after the reboot the root file system is read-only with a RAM overlay; /boot is read-only"
fi

if [ "$BOOT_WAS_RO" = yes ]; then
    mount -o remount,ro /boot && echo "/boot remounted read-only again"
fi

step "done — reboot to apply (log: $LOG$([ "$OVERLAY" = yes ] && echo '; with the overlay this log is not kept after the reboot'))"

#!/bin/bash
# Enable the turnkey AP so users can connect and enter their wifi settings
#
# The network stack is detected at runtime and every setting comes from config/
# next to this script.  Nothing here needs the internet. Calling this with
# --no-reboot re-applies AP mode without rebooting (used by turnkey.service).
# If the system already has a usable client connection on WLAN, do nothing.

set -u
cd "$(dirname "$0")"

# Optional settings from setup-turnkey.sh (WLAN is the only one used here).
[ -r /etc/default/turnkey ] && . /etc/default/turnkey
WLAN="${WLAN:-wlan0}"
SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO=sudo

NO_REBOOT=0
[ "${1:-}" = "--no-reboot" ] && NO_REBOOT=1

has_usable_client_ip() {
    local ip
    ip="$(ip -4 -o addr show dev "$WLAN" 2>/dev/null | awk '$3=="inet"{print $4}' | cut -d/ -f1 | head -n1)"
    [ -n "$ip" ] || return 1
    case "$ip" in
        192.168.4.1|169.254.*) return 1 ;;
        *) return 0 ;;
    esac
}

wifi_client_connected() {
    local link
    link="$(iw dev "$WLAN" link 2>/dev/null || true)"
    echo "$link" | grep -qE '^ *Connected to ' && has_usable_client_ip
}

# Self-heal: on boot checks, if we already have a real client connection, do not start AP.
if [ "$NO_REBOOT" -eq 1 ]; then
    if wifi_client_connected; then
        # Ensure status reflects reality.
        printf '{"status": "connected"}\n' > status.json
        chown pi:pi status.json 2>/dev/null || true
        exit 0
    fi

    # wpa_supplicant can still be associating when this runs.  Do not tear it
    # down and switch the radio to AP mode if the system expected to be a
    # client and has saved credentials; wait for the link and DHCP first.
    prev_status="$(sed -n 's/.*"status" *: *"\([^"]*\)".*/\1/p' status.json 2>/dev/null | head -n1)"
    [ -n "$prev_status" ] || prev_status="disconnected"
    if [ "$prev_status" != "hostapd" ] &&
       grep -q '^ *network *=' wpa.conf 2>/dev/null; then
        echo "turnkey: waiting for WiFi client association before AP fallback"
        for _ in $(seq 1 30); do
            sleep 1
            if wifi_client_connected; then
                printf '{"status": "connected"}\n' > status.json
                chown pi:pi status.json 2>/dev/null || true
                exit 0
            fi
        done
        echo "turnkey: no usable client connection after 30s; entering AP mode"
    fi
    # If status.json says hostapd, we proceed to AP mode (even if not connected).
fi

# Prefer stopping/disabling the unit; only fall back to the disabled config
# file when systemd cannot do it.  All configs live in config/.
stop_service() {
    local unit="$1" disabled="$2" dest="$3"
    if $SUDO systemctl disable --now "$unit" >/dev/null 2>&1; then
        return 0
    fi
    [ -f "$disabled" ] && $SUDO cp "$disabled" "$dest"
}

# Enumerate only the supplicant instances that actually exist for the AP
# interface.  Templates such as wpa_supplicant@.service are skipped.  Other
# radios' supplicants (for example netplan-wpa-wlan0.service when the AP is on
# a USB adapter) must stay up so client-mode internet is not lost.
list_supplicant_units() {
    local pat="${WLAN//./\\.}"
    {
        systemctl list-units --all --no-legend --plain 2>/dev/null
        systemctl list-unit-files --no-legend --plain 2>/dev/null
    } | awk '{print $1}' |
        grep -E "^(wpa_supplicant@|wpa_supplicant-nl80211@|wpa_supplicant-wired@|netplan-wpa-)${pat}\\.service$" |
        sort -u
}

# A station-mode supplicant left running on the AP interface will fight hostapd
# for that radio ("Failed to set beacon parameters").  Stop/disable/mask only
# instances for WLAN, then clear that interface's stale control sockets and
# netplan runtime state.
stop_supplicants() {
    local unit
    if [ "$WLAN" = wlan0 ]; then
        # On the original single-radio setup the generic service owns wlan0.
        $SUDO systemctl disable --now wpa_supplicant.service >/dev/null 2>&1 || true
        $SUDO cp config/wpa_supplicant.conf.disabled /etc/wpa_supplicant/wpa_supplicant.conf 2>/dev/null || true
    fi
    for unit in $(list_supplicant_units); do
        $SUDO systemctl disable --now "$unit" >/dev/null 2>&1 || true
        $SUDO systemctl mask "$unit" >/dev/null 2>&1 || true
    done
    $SUDO rm -f "/run/wpa_supplicant/${WLAN}" "/var/run/wpa_supplicant/${WLAN}" 2>/dev/null || true
    $SUDO rm -f "/run/netplan/wpa-${WLAN}.conf" 2>/dev/null || true
}

# Install a config file, adapting the interface name from the shipped wlan0.
install_config() {
    local src="$1" dest="$2"
    if [ "$WLAN" = wlan0 ]; then
        $SUDO cp "$src" "$dest"
    else
        sed "s/wlan0/$WLAN/g" "$src" | $SUDO tee "$dest" >/dev/null
    fi
}

# Some firmware asserts if scanned while hostapd owns the radio.  When the
# installer disables AP-mode scans, collect the list beforehand instead.
scan_before_ap() {
    [ "${NO_AP_SCAN:-0}" = 1 ] || return 0

    # Always leave a file behind on startup, even if the scan cannot run.
    [ -e ap_ssids.txt ] || : > ap_ssids.txt

    # hostapd owns the radio while active/activating; scanning then can assert
    # the firmware.  Stop it and hold it masked until the existing unmask/start
    # later in this script.
    case "$(systemctl show -p ActiveState --value hostapd.service 2>/dev/null)" in
        active|activating|reloading|deactivating)
            $SUDO systemctl stop hostapd.service >/dev/null 2>&1 || true
            sleep 1
            ;;
    esac
    $SUDO systemctl mask hostapd.service >/dev/null 2>&1 || true

    # Scanning fails on some radios (e.g. Unisoc/uwe5622) when the interface is
    # left in AP mode after hostapd stops.  Switch to managed for the scan;
    # hostapd will put the interface back into AP mode when it starts below.
    $SUDO ip link set "$WLAN" down >/dev/null 2>&1 || true
    $SUDO iw dev "$WLAN" set type managed >/dev/null 2>&1 || true
    $SUDO ip link set "$WLAN" up >/dev/null 2>&1 || true
    for _ in 1 2 3 4 5; do
        ip link show dev "$WLAN" up >/dev/null 2>&1 && break
        sleep 1
    done

    local raw ssids
    if raw="$($SUDO iw dev "$WLAN" scan 2>/dev/null)"; then
        ssids="$(printf '%s\n' "$raw" | sed -n 's/^[[:space:]]*SSID:[[:space:]]*//p' | sort -u)"
        if [ -n "$ssids" ]; then
            printf '%s\n' "$ssids" > ap_ssids.txt
        else
            echo "turnkey: WiFi scan returned no SSIDs; ap_ssids.txt left unchanged" >&2
        fi
    else
        echo "turnkey: WiFi scan failed; ap_ssids.txt left unchanged" >&2
    fi
}

scan_before_ap
# wpa_supplicant must not associate while hostapd owns the radio.
stop_supplicants

if [ -f /etc/dhcpcd.conf ] && command -v dhcpcd >/dev/null 2>&1; then
    # Raspbian: dhcpcd owns wlan0, so give it the AP's static address.
    install_config config/dhcpcd.conf /etc/dhcpcd.conf
else
    # netplan/systemd-networkd: keep netplan's supplicant and (if present)
    # dhcpcd away from the interface, then let networkd own it.
    stop_service dhcpcd.service config/dhcpcd.conf.disabled /etc/dhcpcd.conf
    for f in /etc/netplan/*.yaml /etc/netplan/*.yml; do
        [ -e "$f" ] || continue
        grep -Eq "(^| )${WLAN}:|wifis:" "$f" || continue
        [ -e "$f.turnkey-disabled" ] || $SUDO mv "$f" "$f.turnkey-disabled"
    done
    install_config config/systemd-networkd.conf \
        "/etc/systemd/network/00-turnkey-${WLAN}.network"
    $SUDO networkctl reload >/dev/null 2>&1 || true
fi

# Debian/Armbian ship these units masked; both must be unmasked to serve AP mode.
# dnsmasq supplies the portal's DHCP/DNS, so a masked unit would leave clients
# with no address and no working captive portal.
$SUDO systemctl unmask hostapd.service dnsmasq.service >/dev/null 2>&1 || true

# hostapd and dnsmasq serve the portal from the shipped config files.
$SUDO cp config/hostapd /etc/default/hostapd
install_config config/hostapd.conf /etc/hostapd/hostapd.conf
install_config config/dnsmasq.conf /etc/dnsmasq.conf
# Start sequentially: on USB radios hostapd must first finish switching the
# interface to AP mode.  Starting both in one systemctl call lets dnsmasq race
# that mode change and exit with "unknown interface <ifname>".
$SUDO systemctl start hostapd.service >/dev/null 2>&1 || true
$SUDO systemctl start dnsmasq.service >/dev/null 2>&1 || true

# Mark that we are in AP/provisioning mode.
printf '{"status": "hostapd"}\n' > status.json
chown pi:pi status.json 2>/dev/null || true

[ "$NO_REBOOT" -eq 0 ] && exec /sbin/reboot now
exit 0

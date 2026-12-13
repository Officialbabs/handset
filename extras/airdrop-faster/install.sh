#!/bin/bash
# Faster AirDrop through Owly, for this computer. Run with sudo; --undo takes it all away again.
#
# 1. Owly's data rate. Owly sends at 12 Mbit/s unless told otherwise. This adds to
#    /etc/owly/radio.toml an HT rate the Wi-Fi card can send (MCS 15 on two-antenna cards, else
#    MCS 7, short guard interval) and A-MSDU, unless the file already sets them. Owly uses the
#    rate only towards a peer that says it receives it, and reads the file each time the radio
#    comes up. Tested: a 24 MB video to an iPhone in 49 s with Owly's own rate, 20 s with these.
# 2. owly-stay: Wi-Fi keeps to its access point while AirDrop's radio is up. Owly shares the Wi-Fi
#    connection's channel, so a router moving the computer to its other band (band steering)
#    cuts AirDrop off until it moves back. Nothing changes while the radio is down, and no saved
#    Wi-Fi setting is touched. Tested: a 51 MB video at 2.3 MB/s, the router's request to switch
#    bands mid-transfer declined.
set -e
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
CONF=/etc/owly/radio.toml
MARK="# added by Handset's airdrop-faster"

if [ "${1:-}" = --undo ]; then
    if [ -f "$CONF" ]; then
        sed -i "/^$MARK\$/,+2d" "$CONF"
        [ -s "$CONF" ] || rm -f "$CONF"
    fi
    systemctl stop owly-stay.service 2>/dev/null || true
    rm -f /etc/udev/rules.d/90-owly-stay.rules /etc/systemd/system/owly-stay.service
    rm -rf /usr/local/lib/owly-stay
    systemctl daemon-reload
    udevadm control --reload
    echo "Owly is back on its own rate, and Wi-Fi roams freely during AirDrop again."
    exit 0
fi

command -v owly >/dev/null || { echo "Owly isn't installed (https://github.com/t4t5/owly)."; exit 1; }

# The Wi-Fi card's best HT rate: two spatial streams if it has them.
station=$(sed -nE 's/^\s*station\s*=\s*"([^"]+)".*/\1/p' "$CONF" 2>/dev/null | head -1)
[ -n "$station" ] || station=$(for d in /sys/class/net/*/wireless; do d=${d%/wireless}; d=${d##*/}; [ "$d" != awdl0 ] && echo "$d"; done | head -1)
phy=$(cat "/sys/class/net/$station/phy80211/name" 2>/dev/null || true)
rate=mcs7-sgi
if [ -n "$phy" ] && iw phy "$phy" info 2>/dev/null | grep -q "MCS rate indexes supported: 0-15"; then rate=mcs15-sgi; fi

if grep -qsE '^\s*(tx_rate|tx_amsdu)\s*=' "$CONF"; then
    echo "1/2 $CONF already sets the rate: left as it is."
else
    mkdir -p /etc/owly
    printf '%s\ntx_rate = "%s"\ntx_amsdu = true\n' "$MARK" "$rate" >> "$CONF"
    echo "1/2 Owly sends at $rate with A-MSDU ($CONF)."
fi

install -D -m 755 "$HERE/owly-stay" /usr/local/lib/owly-stay/owly-stay
install -D -m 644 "$HERE/owly-stay.service" /etc/systemd/system/owly-stay.service
install -D -m 644 "$HERE/90-owly-stay.rules" /etc/udev/rules.d/90-owly-stay.rules
systemctl daemon-reload
udevadm control --reload
echo "2/2 Wi-Fi stays on its access point while AirDrop's radio is up (owly-stay)."
echo "Undo: sudo $0 --undo"

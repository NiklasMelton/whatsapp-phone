#!/usr/bin/env bash
# On-Pi diagnostic check for Grandstream HT801 v2 direct-Ethernet SIP/RTP integration.
set -euo pipefail

echo "=== 1. Direct-Ethernet interface (eth0) ==="
ip -4 addr show dev eth0 || true
echo "Carrier: $(cat /sys/class/net/eth0/carrier 2>/dev/null || echo 'unknown')"

echo ""
echo "=== 2. ATA DHCP server & leases ==="
systemctl is-active whatsapp-phone-ata-dhcp.service || true
if [[ -f /run/whatsapp-phone-ata-dhcp/leases ]]; then
  cat /run/whatsapp-phone-ata-dhcp/leases
else
  echo "No DHCP leases file yet."
fi

echo ""
echo "=== 3. SIP UDP port 5060 & wp-rtp-bridge binary ==="
ss -lunp | grep ':5060' || echo "SIP UDP 5060 not listening"
ls -lh /opt/whatsapp-phone/current/native/rtp_bridge/wp-rtp-bridge || true

echo ""
echo "=== 4. PipeWire virtual handset nodes ==="
XDG_RUNTIME_DIR=/run/whatsapp-phone-audio \
PULSE_SERVER=unix:/run/whatsapp-phone-audio/pulse/native \
  pactl list short sinks || true
XDG_RUNTIME_DIR=/run/whatsapp-phone-audio \
PULSE_SERVER=unix:/run/whatsapp-phone-audio/pulse/native \
  pactl list short sources || true

echo ""
echo "=== 5. Local API ATA status ==="
curl -sS http://127.0.0.1/api/ata/status || true
echo ""

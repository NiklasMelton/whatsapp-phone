#!/usr/bin/env bash
# Optional Tailscale installer for zero-port-forwarding emergency remote support.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root: sudo bash $0" >&2
  exit 1
fi

curl -fsSL https://tailscale.com/install.sh | sh
systemctl enable --now tailscaled
echo ""
echo "Run the following to authenticate this Pi into your tailnet:"
echo "  sudo tailscale up --hostname=whatsapp-phone --ssh"

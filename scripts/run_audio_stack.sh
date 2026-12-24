#!/usr/bin/env bash
# Dedicated appliance audio stack supervisor (PipeWire + WirePlumber + pipewire-pulse).
# Uses Type=notify so Chromium and whatsapp-phone NEVER start until whatsapp_handset_sink,
# whatsapp_mic_sink, and whatsapp_handset_mic are verified and pinned as PipeWire defaults.
set -euo pipefail

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/whatsapp-phone-audio}"
export PIPEWIRE_RUNTIME_DIR="${XDG_RUNTIME_DIR}"
export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/pulse/native"

mkdir -p "${XDG_RUNTIME_DIR}"
chmod 700 "${XDG_RUNTIME_DIR}"

cleanup() {
  kill 0 2>/dev/null || true
}
trap cleanup EXIT INT TERM

/usr/bin/pipewire &
PW_PID=$!

PW_READY=0
for _ in $(seq 1 100); do
  if [[ -S "${XDG_RUNTIME_DIR}/pipewire-0" ]]; then
    PW_READY=1
    break
  fi
  sleep 0.1
done
if [[ "${PW_READY}" -ne 1 ]]; then
  echo "ERROR: PipeWire socket ${XDG_RUNTIME_DIR}/pipewire-0 did not appear" >&2
  exit 1
fi

/usr/bin/wireplumber &
WP_PID=$!

/usr/bin/pipewire-pulse &
PULSE_PID=$!

PULSE_READY=0
for _ in $(seq 1 100); do
  if [[ -S "${XDG_RUNTIME_DIR}/pulse/native" ]] && pactl info >/dev/null 2>&1; then
    PULSE_READY=1
    break
  fi
  sleep 0.1
done
if [[ "${PULSE_READY}" -ne 1 ]]; then
  echo "ERROR: pipewire-pulse did not become ready" >&2
  exit 1
fi

# Wait for PipeWire's static virtual sinks to appear
SINKS_READY=0
for _ in $(seq 1 50); do
  if pactl list short sinks 2>/dev/null | grep -q whatsapp_handset_sink \
     && pactl list short sinks 2>/dev/null | grep -q whatsapp_mic_sink; then
    SINKS_READY=1
    break
  fi
  sleep 0.1
done
if [[ "${SINKS_READY}" -ne 1 ]]; then
  echo "ERROR: Virtual sinks whatsapp_handset_sink / whatsapp_mic_sink missing" >&2
  exit 1
fi

# Expose whatsapp_mic_sink.monitor as a true non-monitor Audio/Source so Chromium WebRTC sees it
if ! pactl list short sources 2>/dev/null | grep -q whatsapp_handset_mic; then
  pactl load-module module-remap-source \
    master=whatsapp_mic_sink.monitor \
    source_name=whatsapp_handset_mic \
    channels=1 \
    rate=16000 \
    source_properties='device.description="WhatsApp_Handset_Microphone"'
fi

if ! pactl list short sources 2>/dev/null | grep -q whatsapp_handset_mic; then
  echo "ERROR: Virtual source whatsapp_handset_mic failed to register" >&2
  exit 1
fi

# Pin Chromium WebRTC and prompt playback to the permanent virtual handset nodes
pactl set-default-sink whatsapp_handset_sink
pactl set-default-source whatsapp_handset_mic
pactl set-sink-mute whatsapp_handset_sink 0
pactl set-sink-mute whatsapp_mic_sink 0
pactl set-source-mute whatsapp_handset_mic 0

# Notify systemd ONLY after all virtual nodes and defaults are verified
if command -v systemd-notify >/dev/null 2>&1; then
  systemd-notify --ready --status="PipeWire virtual handset audio ready"
fi

# Exit if any core daemon exits so systemd restarts the audio stack cleanly
wait -n "${PW_PID}" "${WP_PID}" "${PULSE_PID}"

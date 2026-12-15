-- WirePlumber 0.4 fallback (Raspberry Pi OS Bookworm / Debian 12)
-- Disable WirePlumber HFP/HSP AG handling so whatsapp-phone owns BlueZ UUID 0x111F exclusively.
bluez_monitor.properties = {
  ["bluez5.hfphsp-backend"] = "none",
  ["bluez5.roles"] = "[ a2dp_sink a2dp_source ]",
}

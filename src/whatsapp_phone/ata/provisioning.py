"""Grandstream HT801 v2 XML auto-provisioning & direct-Ethernet link inspection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from whatsapp_phone.config import ATAConfig, AudioConfig


@dataclass(frozen=True, slots=True)
class DhcpLease:
    expires_at: int
    mac: str
    ip: str
    hostname: str


def build_ht801_provisioning_xml(
    ata_config: ATAConfig,
    audio_config: AudioConfig,
    *,
    mac: str | None = None,
) -> str:
    """Generate a Grandstream HT801 v2 XML auto-provisioning configuration (cfg.xml).

    Delivered automatically over HTTP when the HT801 v2 receives DHCP Option 66 / 160
    from the Raspberry Pi's direct-Ethernet DHCP server (`eth0`).
    """
    sip_server = (
        ata_config.server_ip
        if ata_config.sip_port == 5060
        else f"{ata_config.server_ip}:{ata_config.sip_port}"
    )
    user = escape(ata_config.sip_user)
    password = escape(ata_config.sip_password)
    server = escape(sip_server)
    dial_plan = escape(ata_config.dial_plan)

    # Grandstream codec IDs: 8 = PCMA (G.711 A-law), 0 = PCMU (G.711 u-law)
    if audio_config.rtp_codec == "pcmu":
        codec1, codec2 = "0", "8"
    else:
        codec1, codec2 = "8", "0"

    clean_mac = "".join(ch for ch in (mac or "") if ch.isalnum()).lower()
    mac_element = f"  <mac>{clean_mac}</mac>\n" if len(clean_mac) == 12 else ""

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gs_provision version="1">\n'
        f"{mac_element}"
        '  <config version="1">\n'
        "    <!-- Profile / FXS Port 1 Active -->\n"
        "    <P271>1</P271>\n"
        "    <!-- Primary SIP Server (Raspberry Pi direct Ethernet) -->\n"
        f"    <P47>{server}</P47>\n"
        "    <!-- SIP Account Credentials (set both Profile 1 and FXS Port 1 tags) -->\n"
        f"    <P35>{user}</P35>\n"
        f"    <P36>{user}</P36>\n"
        f"    <P34>{password}</P34>\n"
        f"    <P4060>{user}</P4060>\n"
        f"    <P4090>{user}</P4090>\n"
        f"    <P4120>{password}</P4120>\n"
        "    <P3>WhatsApp Phone</P3>\n"
        "    <P270>WhatsApp Phone</P270>\n"
        "    <!-- Fast SIP Registration (2 min) for quick recovery after Pi restarts -->\n"
        "    <P31>1</P31>\n"
        "    <P32>2</P32>\n"
        "    <!-- Dialing: '#' sends immediately, 4s timeout, disable local star codes -->\n"
        "    <P72>1</P72>\n"
        "    <P85>4</P85>\n"
        "    <P191>0</P191>\n"
        f"    <P4200>{dial_plan}</P4200>\n"
        "    <!-- Preferred Vocoders: G.711 A-law / u-law -->\n"
        f"    <P57>{codec1}</P57>\n"
        f"    <P58>{codec2}</P58>\n"
        "    <!-- RFC 2833 / 4733 DTMF -->\n"
        "    <P79>101</P79>\n"
        "    <!-- Keep DHCP Option 66 provisioning enabled -->\n"
        "    <P145>1</P145>\n"
        "  </config>\n"
        "</gs_provision>\n"
    )


def read_ethernet_carrier(interface: str, *, sys_net_root: Path = Path("/sys/class/net")) -> bool:
    """Return True if the Linux Ethernet interface reports physical carrier link up."""
    carrier_path = sys_net_root / interface / "carrier"
    try:
        return carrier_path.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        return False


def read_dhcp_leases(lease_file: Path | str) -> list[DhcpLease]:
    """Parse a dnsmasq leases file (`<expiry> <mac> <ip> <hostname> <client-id>`)."""
    path = Path(lease_file)
    if not path.is_file():
        return []
    leases: list[DhcpLease] = []
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for raw_line in content.splitlines():
        parts = raw_line.split()
        if len(parts) < 4:
            continue
        expiry = int(parts[0]) if parts[0].isdigit() else 0
        mac = parts[1].upper()
        ip = parts[2]
        hostname = "" if parts[3] == "*" else parts[3]
        leases.append(DhcpLease(expires_at=expiry, mac=mac, ip=ip, hostname=hostname))
    return leases

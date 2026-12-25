"""Grandstream HT801 v2 XML auto-provisioning & direct-Ethernet link inspection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from whatsapp_phone.config import (
    DEFAULT_ATA_DIAL_PLAN,
    LEGACY_DEFAULT_ATA_DIAL_PLAN,
    ATAConfig,
    AudioConfig,
)


def build_effective_dial_plan(
    dial_plan: str,
    *,
    default_country_code: str = "+353",
    smart_us_uk_ie_dialing: bool = True,
) -> str:
    """Resolve the Grandstream HT801 v2 dial plan string (`P4200`).

    When configured as ``"auto"`` (or the legacy generic wildcard default), builds a
    fixed-length-aware dial plan so standard phone numbers and service codes (*0, **999)
    fire SIP INVITE immediately (0s wait) instead of sitting on the inter-digit timeout,
    while `x+` at the far right allows speed dials and variable-length numbers to wait
    safely for `P85` (rotary-friendly).
    """
    cleaned = dial_plan.strip()
    if (
        cleaned
        and cleaned.lower() != DEFAULT_ATA_DIAL_PLAN
        and cleaned != LEGACY_DEFAULT_ATA_DIAL_PLAN
    ):
        return cleaned

    cc_digits = "".join(ch for ch in default_country_code if ch.isdigit()) or "353"

    if smart_us_uk_ie_dialing and cc_digits in {"1", "44", "353"}:
        # Unified US (+1) / UK (+44) / Ireland (+353) instant dialing:
        # - Emergency numbers (911 / 112 / 999) -> 0s (triggers immediate warning prompt)
        # - US/CA 10-digit (excluding 353 & 44 prefixes so bare IE/UK country codes never
        #   truncate at 10 digits) & 11-digit (1[2-9]xxxxxxxxx) -> 0s
        # - Irish mobiles with 353 / 3530 / 08 -> 0s (12d / 13d / 10d)
        # - UK mobiles with 447 / 4407 / 07 & 11-digit UK landlines (02/03/01[2-9]) -> 0s
        # - Irish landlines (01/02x/04x-09x, 353x+), 9-digit bare Irish mobiles (8[35679]...),
        #   UK 44x+ / 011x, US 44x 10-digit, international (00/011), and speed dials wait for
        #   P85 (4s) or '#' via 353x+ / 44x+ / 011x+ / 0[1-79]x+ / 00x+ / x+.
        return (
            "{ 911 | 112 | 999 "
            "| [256789]xxxxxxxxx | 3[012346789]xxxxxxxx | 35[012456789]xxxxxxx "
            "| 4[012356789]xxxxxxxx | 1[2-9]xxxxxxxxx "
            "| 3538[35679]xxxxxxx | 35308[35679]xxxxxxx | 353x+ "
            "| 447xxxxxxxxx | 4407xxxxxxxxx | 44x+ "
            "| 08[35679]xxxxxxx | 07xxxxxxxxx | 02xxxxxxxxx | 03xxxxxxxxx | 01[2-9]xxxxxxxx "
            "| 011x+ | 0[1-79]x+ | 00x+ | *0 | **999 | x+ }"
        )

    if cc_digits == "1":
        # NANP (+1): 10-digit & 11-digit numbers + service codes send immediately (0s) once
        # complete; x+ at the far right allows speed dials & international numbers to wait
        # for P85 (safe for rotary pulse dialing) without firing prematurely on digit 1.
        return (
            "{ 911 | 112 | 999 | [2-9]xxxxxxxxx | 1[2-9]xxxxxxxxx "
            "| 011x+ | 00x+ | *0 | **999 | x+ }"
        )
    if cc_digits == "353":
        # Ireland (+353): 10-digit Irish mobiles (083/085/086/087/089), bare 353 mobiles, &
        # service codes send immediately (0s); landlines, international (00), & speed dials
        # wait for P85 or '#'.
        return (
            "{ 911 | 112 | 999 | 08[35679]xxxxxxx | 3538[35679]xxxxxxx | 35308[35679]xxxxxxx "
            "| 353x+ | 0[1-79]x+ | 00x+ | *0 | **999 | x+ }"
        )
    if cc_digits == "44":
        # UK (+44): 11-digit mobiles (07...), bare 447 mobiles, & service codes send immediately.
        return (
            "{ 911 | 112 | 999 | 07xxxxxxxxx | 447xxxxxxxxx | 4407xxxxxxxxx "
            "| 44x+ | 0[12389]x+ | 00x+ | *0 | **999 | x+ }"
        )
    return "{ 911 | 112 | 999 | *0 | **999 | x+ | *x+ | **x+ | *xx*x+ }"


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
    default_country_code: str = "+353",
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
    effective_dial_plan = build_effective_dial_plan(
        ata_config.dial_plan,
        default_country_code=default_country_code,
        smart_us_uk_ie_dialing=ata_config.smart_us_uk_ie_dialing,
    )
    dial_plan = escape(effective_dial_plan)
    no_key_timeout = max(1, min(15, int(ata_config.no_key_timeout_sec)))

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
        f"    <!-- Dialing: '#' sends immediately, {no_key_timeout}s timeout -->\n"
        "    <P72>1</P72>\n"
        f"    <P85>{no_key_timeout}</P85>\n"
        "    <P191>0</P191>\n"
        f"    <P4200>{dial_plan}</P4200>\n"
        "    <!-- Preferred Vocoders: G.711 A-law / u-law -->\n"
        f"    <P57>{codec1}</P57>\n"
        f"    <P58>{codec2}</P58>\n"
        "    <!-- RFC 2833 / 4733 DTMF -->\n"
        "    <P79>101</P79>\n"
        "    <!-- Auto-provisioning over direct Ethernet HTTP + instant SIP check-sync -->\n"
        "    <P145>1</P145>\n"
        "    <P212>1</P212>\n"
        f"    <P237>{escape(ata_config.server_ip)}/provision</P237>\n"
        "    <P194>3</P194>\n"
        "    <P193>60</P193>\n"
        "    <P4428>1</P4428>\n"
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

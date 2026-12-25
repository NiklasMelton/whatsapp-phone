"""Unit & wire-protocol tests for Grandstream HT801 v2 SIP/SDP/Digest & XML provisioning."""

from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from xml.etree import ElementTree

from whatsapp_phone.ata.interface import (
    AnswerCommandEvent,
    DialCommandEvent,
    DtmfCommandEvent,
    HandsetEvent,
    HangupCommandEvent,
)
from whatsapp_phone.ata.provisioning import (
    build_effective_dial_plan,
    build_ht801_provisioning_xml,
    read_dhcp_leases,
    read_ethernet_carrier,
)
from whatsapp_phone.ata.sip_gateway import SIP_REALM, GrandstreamSIPGateway
from whatsapp_phone.ata.sip_message import (
    CODEC_PCMA,
    CODEC_PCMU,
    PT_PCMA,
    PT_PCMU,
    SipRequest,
    SipResponse,
    build_digest_authorization,
    build_digest_challenge,
    build_sdp,
    parse_sdp,
    parse_sip_message,
    parse_uri_user,
    select_codec,
    verify_digest_auth,
)
from whatsapp_phone.config import ATAConfig, AudioConfig


def _make_digest_header(
    *,
    username: str,
    password: str,
    realm: str,
    nonce: str,
    method: str,
    uri: str,
    nc: str = "00000001",
    cnonce: str = "abcdef01",
    qop: str = "auth",
) -> str:
    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode()).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
    resp = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode()).hexdigest()
    return (
        f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
        f'uri="{uri}", response="{resp}", algorithm=MD5, qop={qop}, nc={nc}, cnonce="{cnonce}"'
    )


def test_sip_parsing_url_decoding_and_sdp_negotiation() -> None:
    raw = (
        b"INVITE sip:*0%23@10.77.0.1 SIP/2.0\r\n"
        b"Via: SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bK1234;rport\r\n"
        b"From: <sip:1001@10.77.0.1>;tag=abc123\r\n"
        b"To: <sip:*0%23@10.77.0.1>\r\n"
        b"Call-ID: test-call-1@10.77.0.10\r\n"
        b"CSeq: 10 INVITE\r\n"
        b"Contact: <sip:1001@10.77.0.10:5060>\r\n"
        b"Content-Type: application/sdp\r\n"
        b"Content-Length: 141\r\n"
        b"\r\n"
        b"v=0\r\n"
        b"o=1001 8000 8000 IN IP4 10.77.0.10\r\n"
        b"s=SIP Call\r\n"
        b"c=IN IP4 10.77.0.10\r\n"
        b"t=0 0\r\n"
        b"m=audio 5004 RTP/AVP 0 8 101\r\n"
        b"a=rtpmap:101 telephone-event/8000\r\n"
    )
    msg = parse_sip_message(raw)
    assert isinstance(msg, SipRequest)
    assert msg.method == "INVITE"
    assert parse_uri_user(msg.uri) == "*0#"
    assert msg.cseq == (10, "INVITE")

    sdp = parse_sdp(msg.body)
    assert sdp is not None
    assert sdp.ip == "10.77.0.10"
    assert sdp.port == 5004
    assert sdp.payload_types == (0, 8, 101)
    assert sdp.dtmf_pt == 101

    assert select_codec(sdp.payload_types, "auto") == (CODEC_PCMU, PT_PCMU)
    assert select_codec(sdp.payload_types, "pcma") == (CODEC_PCMA, PT_PCMA)
    assert select_codec(sdp.payload_types, "pcmu") == (CODEC_PCMU, PT_PCMU)


def test_digest_auth_verification() -> None:
    hdr = _make_digest_header(
        username="1001",
        password="secret-pw",
        realm=SIP_REALM,
        nonce="deadbeef",
        method="REGISTER",
        uri="sip:10.77.0.1",
    )
    assert (
        verify_digest_auth(
            hdr,
            method="REGISTER",
            expected_user="1001",
            password="secret-pw",
            realm=SIP_REALM,
            valid_nonces={"deadbeef"},
        )
        is True
    )
    assert (
        verify_digest_auth(
            hdr,
            method="REGISTER",
            expected_user="1001",
            password="wrong-pw",
            realm=SIP_REALM,
            valid_nonces={"deadbeef"},
        )
        is False
    )


def test_ht801_provisioning_xml_and_dhcp_lease_parsing(tmp_path: Path) -> None:
    ata_cfg = ATAConfig(
        server_ip="10.77.0.1",
        sip_port=5060,
        sip_user="1001",
        sip_password="pw<1>&2",
    )
    audio_cfg = AudioConfig(rtp_codec="pcmu")
    xml_text = build_ht801_provisioning_xml(ata_cfg, audio_cfg, mac="C0:74:AD:11:22:33")
    root = ElementTree.fromstring(xml_text)
    assert root.tag == "gs_provision"
    assert root.findtext("mac") == "c074ad112233"
    cfg_node = root.find("config")
    assert cfg_node is not None
    assert cfg_node.findtext("P271") == "1"
    assert cfg_node.findtext("P47") == "10.77.0.1"
    assert cfg_node.findtext("P35") == "1001"
    assert cfg_node.findtext("P4060") == "1001"
    assert cfg_node.findtext("P34") == "pw<1>&2"
    assert cfg_node.findtext("P57") == "0"
    assert cfg_node.findtext("P58") == "8"
    assert cfg_node.findtext("P85") == "4"
    assert cfg_node.findtext("P191") == "0"
    assert cfg_node.findtext("P212") == "1"
    assert cfg_node.findtext("P237") == "10.77.0.1/provision"
    assert cfg_node.findtext("P194") == "3"
    assert cfg_node.findtext("P193") == "60"
    assert cfg_node.findtext("P4428") == "1"
    p4200_ie = cfg_node.findtext("P4200") or ""
    assert "08[35679]xxxxxxx" in p4200_ie
    assert "3538[35679]xxxxxxx" in p4200_ie
    assert "353x+" in p4200_ie
    assert "447xxxxxxxxx" in p4200_ie
    assert "44x+" in p4200_ie
    assert "07xxxxxxxxx" in p4200_ie
    assert "1[2-9]xxxxxxxxx" in p4200_ie
    assert "01[2-9]xxxxxxxx" in p4200_ie
    assert "**999" in p4200_ie
    assert "| x |" not in p4200_ie

    # Verify fixed-length rules in the smart dial plan do NOT fire early at 10 digits
    # for bare 353... / 44... numbers, while US 10d and IE/UK full mobiles fire immediately.
    raw_rules = [r.strip() for r in p4200_ie.strip("{} ").split("|")]
    fixed_regexes = [
        re.compile(
            "^"
            + r.replace("*", r"\*").replace("x", "[0-9]")
            + "$"
        )
        for r in raw_rules
        if "+" not in r
    ]

    def _fires_immediately(digits: str) -> bool:
        return any(rx.match(digits) is not None for rx in fixed_regexes)

    assert not _fires_immediately("3538319772")  # 10-digit prefix of 353831977232 must NOT fire
    assert _fires_immediately("353831977232")  # full 12-digit Irish mobile with 353 fires
    assert _fires_immediately("3530831977232")  # full 13-digit Irish mobile with 3530 fires
    assert not _fires_immediately("4479111234")  # 10-digit prefix of 447911123456 must NOT fire
    assert _fires_immediately("447911123456")  # full 12-digit UK mobile with 44 fires
    assert not _fires_immediately("831977232")  # 9-digit bare Irish mobile waits for timeout/#
    assert _fires_immediately("0831977232")  # 10-digit Irish mobile with 0 fires
    assert _fires_immediately("8166950982")  # 10-digit US fires
    assert _fires_immediately("3145551234")  # 10-digit US 3xx fires
    assert _fires_immediately("3525551234")  # 10-digit US 35x (non-353) fires
    assert _fires_immediately("4155551234")  # 10-digit US 4xx (non-44x) fires
    assert _fires_immediately("8325551234")  # 10-digit US 83x fires
    assert _fires_immediately("14405551234")  # 11-digit US 1-44x fires

    # Disabling smart_us_uk_ie_dialing reverts to single-country dial plan
    xml_us = build_ht801_provisioning_xml(
        ATAConfig(no_key_timeout_sec=4, smart_us_uk_ie_dialing=False),
        audio_cfg,
        default_country_code="+1",
    )
    cfg_us = ElementTree.fromstring(xml_us).find("config")
    assert cfg_us is not None
    assert cfg_us.findtext("P85") == "4"
    p4200_us = cfg_us.findtext("P4200") or ""
    assert "[2-9]xxxxxxxxx" in p4200_us
    assert "1[2-9]xxxxxxxxx" in p4200_us
    assert "07xxxxxxxxx" not in p4200_us
    assert "011x+" in p4200_us
    assert "| x |" not in p4200_us
    assert "x+" in p4200_us

    # Other countries, legacy default migration, and custom overrides
    assert "07xxxxxxxxx" in build_effective_dial_plan(
        "auto", default_country_code="+44", smart_us_uk_ie_dialing=False
    )
    assert "07xxxxxxxxx" not in build_effective_dial_plan(
        "auto", default_country_code="+49", smart_us_uk_ie_dialing=False
    )
    assert "x+" in build_effective_dial_plan(
        "auto", default_country_code="+49", smart_us_uk_ie_dialing=False
    )
    assert "[2-9]xxxxxxxxx" in build_effective_dial_plan(
        "{ x+ | *x+ | **x+ | *xx*x+ }", default_country_code="+1", smart_us_uk_ie_dialing=False
    )
    assert build_effective_dial_plan("{ 911 | x+ }", default_country_code="+1") == "{ 911 | x+ }"

    # DHCP leases file parsing
    leases_path = tmp_path / "leases"
    leases_path.write_text(
        "1799999999 c0:74:ad:11:22:33 10.77.0.10 ht801 01:c0:74:ad:11:22:33\n",
        encoding="utf-8",
    )
    leases = read_dhcp_leases(leases_path)
    assert len(leases) == 1
    assert leases[0].ip == "10.77.0.10"
    assert leases[0].mac == "C0:74:AD:11:22:33"
    assert leases[0].hostname == "ht801"

    # Ethernet carrier reader
    eth_dir = tmp_path / "eth0"
    eth_dir.mkdir()
    (eth_dir / "carrier").write_text("1\n", encoding="utf-8")
    assert read_ethernet_carrier("eth0", sys_net_root=tmp_path) is True
    (eth_dir / "carrier").write_text("0\n", encoding="utf-8")
    assert read_ethernet_carrier("eth0", sys_net_root=tmp_path) is False


class _InMemoryUdpTransport:
    """In-memory DatagramTransport stub capturing exact SIP UDP bytes sent by the gateway."""

    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sent.append((data, addr))

    def close(self) -> None:
        self.closed = True

    def pop_msg(self) -> tuple[SipRequest | SipResponse, tuple[str, int]]:
        assert self.sent, "Expected SIP datagram to be sent"
        raw, addr = self.sent.pop(0)
        msg = parse_sip_message(raw)
        assert msg is not None
        return msg, addr


def test_sip_gateway_register_outgoing_incoming_and_cancel_flows() -> None:
    async def _run() -> None:
        ata_cfg = ATAConfig(
            server_ip="10.77.0.1",
            sip_bind_host="10.77.0.1",
            sip_port=5060,
            sip_user="1001",
            sip_password="test-password",
            options_interval_sec=60.0,
        )
        gw = GrandstreamSIPGateway(ata_cfg, AudioConfig(), enable_rtp_bridge=False)
        tx = _InMemoryUdpTransport()
        gw._transport = tx  # type: ignore[assignment]
        events: list[HandsetEvent] = []

        async def _on_event(ev: HandsetEvent) -> None:
            events.append(ev)

        gw.set_event_callback(_on_event)
        ata_addr = ("10.77.0.10", 5060)

        try:
            # 1. REGISTER without auth -> 401 Unauthorized with Digest challenge
            reg1 = SipRequest(
                method="REGISTER",
                uri="sip:10.77.0.1:5060",
                headers=[
                    ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKreg1;rport"),
                    ("From", "<sip:1001@10.77.0.1>;tag=ata1"),
                    ("To", "<sip:1001@10.77.0.1>"),
                    ("Call-ID", "reg-call-1@10.77.0.10"),
                    ("CSeq", "1 REGISTER"),
                    ("Contact", "<sip:1001@10.77.0.10:5060>"),
                    ("User-Agent", "Grandstream HT801 V2 1.0.5.7"),
                    ("Expires", "120"),
                ],
            )
            await gw._handle_datagram(reg1.to_bytes(), ata_addr)
            r401, dest = tx.pop_msg()
            assert dest == ata_addr
            assert isinstance(r401, SipResponse)
            assert r401.status_code == 401
            www_auth = r401.get_header("www-authenticate") or ""
            m_nonce = re.search(r'nonce="([^"]+)"', www_auth)
            assert m_nonce is not None
            nonce = m_nonce.group(1)

            # 2. REGISTER with Digest Authorization -> 200 OK
            auth_hdr = _make_digest_header(
                username="1001",
                password="test-password",
                realm=SIP_REALM,
                nonce=nonce,
                method="REGISTER",
                uri="sip:10.77.0.1:5060",
            )
            reg2 = SipRequest(
                method="REGISTER",
                uri="sip:10.77.0.1:5060",
                headers=[
                    ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKreg2;rport"),
                    ("From", "<sip:1001@10.77.0.1>;tag=ata1"),
                    ("To", "<sip:1001@10.77.0.1>"),
                    ("Call-ID", "reg-call-1@10.77.0.10"),
                    ("CSeq", "2 REGISTER"),
                    ("Authorization", auth_hdr),
                    ("Contact", "<sip:1001@10.77.0.10:5060>"),
                    ("User-Agent", "Grandstream HT801 V2 1.0.5.7"),
                    ("Expires", "120"),
                ],
            )
            await gw._handle_datagram(reg2.to_bytes(), ata_addr)
            r200, _ = tx.pop_msg()
            assert isinstance(r200, SipResponse)
            assert r200.status_code == 200
            st = gw.status()
            assert st.registered is True
            assert st.connected is True
            assert st.ata_ip == "10.77.0.10"
            assert st.user_agent == "Grandstream HT801 V2 1.0.5.7"

            # 3. Outgoing call from HT801 -> Pi (INVITE -> 100 -> 183 -> 200 -> INFO DTMF -> BYE)
            ata_sdp = build_sdp(local_ip="10.77.0.10", local_port=5004, codecs=(CODEC_PCMA,))
            inv = SipRequest(
                method="INVITE",
                uri="sip:1@10.77.0.1:5060",
                headers=[
                    ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKinv1;rport"),
                    ("From", "<sip:1001@10.77.0.1>;tag=out1"),
                    ("To", "<sip:1@10.77.0.1>"),
                    ("Call-ID", "out-call-1@10.77.0.10"),
                    ("CSeq", "1 INVITE"),
                    ("Contact", "<sip:1001@10.77.0.10:5060>"),
                    ("Content-Type", "application/sdp"),
                ],
                body=ata_sdp,
            )
            await gw._handle_datagram(inv.to_bytes(), ata_addr)
            r100, _ = tx.pop_msg()
            assert isinstance(r100, SipResponse)
            assert r100.status_code == 100
            assert events[-1] == DialCommandEvent(digits="1")

            await gw.notify_outgoing_dialing("+353871112222")
            r183, _ = tx.pop_msg()
            assert isinstance(r183, SipResponse)
            assert r183.status_code == 183
            assert parse_sdp(r183.body) is not None

            await gw.notify_outgoing_alerting("+353871112222")
            r200_inv, _ = tx.pop_msg()
            assert isinstance(r200_inv, SipResponse)
            assert r200_inv.status_code == 200

            # Subsequent notify_call_active is a clean no-op once 200 OK was already sent
            await gw.notify_call_active("+353871112222", incoming=False)
            assert not tx.sent

            # ACK + SIP INFO DTMF + BYE from HT801
            ack = SipRequest(
                method="ACK",
                uri="sip:1@10.77.0.1:5060",
                headers=[
                    ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKack1"),
                    ("From", "<sip:1001@10.77.0.1>;tag=out1"),
                    ("To", r200_inv.to_header),
                    ("Call-ID", "out-call-1@10.77.0.10"),
                    ("CSeq", "1 ACK"),
                ],
            )
            await gw._handle_datagram(ack.to_bytes(), ata_addr)

            info = SipRequest(
                method="INFO",
                uri="sip:1@10.77.0.1:5060",
                headers=[
                    ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKinf1"),
                    ("From", "<sip:1001@10.77.0.1>;tag=out1"),
                    ("To", r200_inv.to_header),
                    ("Call-ID", "out-call-1@10.77.0.10"),
                    ("CSeq", "2 INFO"),
                    ("Content-Type", "application/dtmf-relay"),
                ],
                body="Signal=5\r\nDuration=160\r\n",
            )
            await gw._handle_datagram(info.to_bytes(), ata_addr)
            r200_info, _ = tx.pop_msg()
            assert isinstance(r200_info, SipResponse)
            assert r200_info.status_code == 200
            assert events[-1] == DtmfCommandEvent(tone="5")

            bye = SipRequest(
                method="BYE",
                uri="sip:1@10.77.0.1:5060",
                headers=[
                    ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKbye1"),
                    ("From", "<sip:1001@10.77.0.1>;tag=out1"),
                    ("To", r200_inv.to_header),
                    ("Call-ID", "out-call-1@10.77.0.10"),
                    ("CSeq", "3 BYE"),
                ],
            )
            await gw._handle_datagram(bye.to_bytes(), ata_addr)
            r200_bye, _ = tx.pop_msg()
            assert isinstance(r200_bye, SipResponse)
            assert r200_bye.status_code == 200
            assert events[-1] == HangupCommandEvent()

            # 4. Incoming WhatsApp call (Pi -> HT801 INVITE -> 180 -> 200 -> ACK -> Pi BYE)
            await gw.notify_incoming_ring("+353871112222", "Niklas")
            in_inv, _ = tx.pop_msg()
            assert isinstance(in_inv, SipRequest)
            assert in_inv.method == "INVITE"
            assert '"Niklas"' in in_inv.from_header
            assert "+353871112222" in in_inv.from_header

            ringing = SipResponse(
                status_code=180,
                reason="Ringing",
                headers=[
                    *[("Via", v) for v in in_inv.via_headers],
                    ("From", in_inv.from_header),
                    ("To", f"{in_inv.to_header};tag=ata-in1"),
                    ("Call-ID", in_inv.call_id),
                    ("CSeq", "1 INVITE"),
                ],
            )
            await gw._handle_datagram(ringing.to_bytes(), ata_addr)

            answer = SipResponse(
                status_code=200,
                reason="OK",
                headers=[
                    *[("Via", v) for v in in_inv.via_headers],
                    ("From", in_inv.from_header),
                    ("To", f"{in_inv.to_header};tag=ata-in1"),
                    ("Call-ID", in_inv.call_id),
                    ("CSeq", "1 INVITE"),
                    ("Contact", "<sip:1001@10.77.0.10:5060>"),
                    ("Content-Type", "application/sdp"),
                ],
                body=ata_sdp,
            )
            await gw._handle_datagram(answer.to_bytes(), ata_addr)
            pi_ack, _ = tx.pop_msg()
            assert isinstance(pi_ack, SipRequest)
            assert pi_ack.method == "ACK"
            assert events[-1] == AnswerCommandEvent()

            await gw.notify_call_ended()
            pi_bye, _ = tx.pop_msg()
            assert isinstance(pi_bye, SipRequest)
            assert pi_bye.method == "BYE"

            # 5. Incoming call cancelled before answer -> Pi sends CANCEL with matching Via branch
            await gw.notify_incoming_ring("+353871112222", "Niklas")
            in_inv2, _ = tx.pop_msg()
            assert isinstance(in_inv2, SipRequest)
            await gw.notify_call_ended()
            pi_cancel, _ = tx.pop_msg()
            assert isinstance(pi_cancel, SipRequest)
            assert pi_cancel.method == "CANCEL"
            assert pi_cancel.via_headers == in_inv2.via_headers
        finally:
            await gw.stop()

    asyncio.run(_run())


def test_default_open_local_link_accepts_any_user_without_password() -> None:
    async def _run() -> None:
        ata_cfg = ATAConfig()  # default: sip_password="" (open direct-Ethernet link)
        assert ata_cfg.sip_password == ""
        gw = GrandstreamSIPGateway(ata_cfg, AudioConfig(), enable_rtp_bridge=False)
        tx = _InMemoryUdpTransport()
        gw._transport = tx  # type: ignore[assignment]

        reg = SipRequest(
            method="REGISTER",
            uri="sip:10.77.0.1:5060",
            headers=[
                ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKopen1;rport"),
                ("From", "<sip:landline@10.77.0.1>;tag=open1"),
                ("To", "<sip:landline@10.77.0.1>"),
                ("Call-ID", "open-reg-1@10.77.0.10"),
                ("CSeq", "1 REGISTER"),
                ("Contact", "<sip:landline@10.77.0.10:5060>"),
                ("Expires", "120"),
            ],
        )
        await gw._handle_datagram(reg.to_bytes(), ("10.77.0.10", 5060))
        resp, _ = tx.pop_msg()
        assert isinstance(resp, SipResponse)
        assert resp.status_code == 200
        st = gw.status()
        assert st.registered is True
        assert st.sip_user == "landline"
        assert st.ata_ip == "10.77.0.10"
        await gw.stop()

    asyncio.run(_run())


def test_sip_notify_check_sync_direct_and_401_digest_retry() -> None:
    async def _run() -> None:
        ata_cfg = ATAConfig(
            server_ip="10.77.0.1",
            sip_bind_host="10.77.0.1",
            sip_port=5060,
            sip_user="1001",
            sip_password="sync-password",
            options_interval_sec=60.0,
        )
        gw = GrandstreamSIPGateway(ata_cfg, AudioConfig(), enable_rtp_bridge=False)
        tx = _InMemoryUdpTransport()
        gw._transport = tx  # type: ignore[assignment]
        ata_addr = ("10.77.0.10", 5060)

        # Register the ATA first
        reg1 = SipRequest(
            method="REGISTER",
            uri="sip:10.77.0.1:5060",
            headers=[
                ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKsync1;rport"),
                ("From", "<sip:1001@10.77.0.1>;tag=sync1"),
                ("To", "<sip:1001@10.77.0.1>"),
                ("Call-ID", "sync-reg@10.77.0.10"),
                ("CSeq", "1 REGISTER"),
                ("Contact", "<sip:1001@10.77.0.10:5060>"),
                ("Expires", "120"),
            ],
        )
        await gw._handle_datagram(reg1.to_bytes(), ata_addr)
        r401, _ = tx.pop_msg()
        assert isinstance(r401, SipResponse)
        m_nonce = re.search(r'nonce="([^"]+)"', r401.get_header("www-authenticate") or "")
        assert m_nonce is not None
        auth_reg = build_digest_authorization(
            r401.get_header("www-authenticate") or "",
            method="REGISTER",
            username="1001",
            password="sync-password",
            uri="sip:10.77.0.1:5060",
        )
        assert auth_reg is not None
        reg2 = SipRequest(
            method="REGISTER",
            uri="sip:10.77.0.1:5060",
            headers=[
                ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKsync2;rport"),
                ("From", "<sip:1001@10.77.0.1>;tag=sync1"),
                ("To", "<sip:1001@10.77.0.1>"),
                ("Call-ID", "sync-reg@10.77.0.10"),
                ("CSeq", "2 REGISTER"),
                ("Authorization", auth_reg),
                ("Contact", "<sip:1001@10.77.0.10:5060>"),
                ("Expires", "120"),
            ],
        )
        await gw._handle_datagram(reg2.to_bytes(), ata_addr)
        r200, _ = tx.pop_msg()
        assert isinstance(r200, SipResponse) and r200.status_code == 200

        # 1. Direct 200 OK to SIP NOTIFY Event: check-sync
        task1 = asyncio.create_task(gw.request_reprovision(reboot=False, timeout_sec=2.0))
        await asyncio.sleep(0.01)
        notify1, dest = tx.pop_msg()
        assert dest == ata_addr
        assert isinstance(notify1, SipRequest)
        assert notify1.method == "NOTIFY"
        assert notify1.get_header("event") == "check-sync"

        ok1 = SipResponse(
            status_code=200,
            reason="OK",
            headers=[
                *[("Via", v) for v in notify1.via_headers],
                ("From", notify1.from_header),
                ("To", f"{notify1.to_header};tag=ata-n1"),
                ("Call-ID", notify1.call_id),
                ("CSeq", notify1.get_header("cseq") or "2 NOTIFY"),
            ],
        )
        await gw._handle_datagram(ok1.to_bytes(), ata_addr)
        assert await task1 is True

        # 2. HT801 challenges NOTIFY with 401 -> gateway auto-retries with MD5 Digest -> 200 OK
        task2 = asyncio.create_task(gw.request_reprovision(reboot=True, timeout_sec=2.0))
        await asyncio.sleep(0.01)
        notify2, _ = tx.pop_msg()
        assert isinstance(notify2, SipRequest)
        assert notify2.get_header("event") == "check-sync;reboot=true"

        challenge = SipResponse(
            status_code=401,
            reason="Unauthorized",
            headers=[
                *[("Via", v) for v in notify2.via_headers],
                ("From", notify2.from_header),
                ("To", f"{notify2.to_header};tag=ata-n2"),
                ("Call-ID", notify2.call_id),
                ("CSeq", notify2.get_header("cseq") or "3 NOTIFY"),
                ("WWW-Authenticate", build_digest_challenge("ht801", "nonce1234")),
            ],
        )
        await gw._handle_datagram(challenge.to_bytes(), ata_addr)
        await asyncio.sleep(0.01)

        notify2_auth, _ = tx.pop_msg()
        assert isinstance(notify2_auth, SipRequest)
        auth_hdr = notify2_auth.get_header("authorization") or ""
        assert verify_digest_auth(
            auth_hdr,
            method="NOTIFY",
            expected_user="1001",
            password="sync-password",
            realm="ht801",
            valid_nonces={"nonce1234"},
        )
        ok2 = SipResponse(
            status_code=200,
            reason="OK",
            headers=[
                *[("Via", v) for v in notify2_auth.via_headers],
                ("From", notify2_auth.from_header),
                ("To", f"{notify2_auth.to_header};tag=ata-n2"),
                ("Call-ID", notify2_auth.call_id),
                ("CSeq", notify2_auth.get_header("cseq") or "4 NOTIFY"),
            ],
        )
        await gw._handle_datagram(ok2.to_bytes(), ata_addr)
        assert await task2 is True
        await gw.stop()

    asyncio.run(_run())

"""Grandstream HT801 v2 SIP/RTP Gateway over direct Ethernet.

Implements a lightweight, zero-dependency RFC 3261 UDP SIP server/B2BUA tailored
for a directly connected Grandstream HT801 v2 ATA, spawning `wp-rtp-bridge` to
bridge G.711 (PCMA/PCMU) RTP audio cleanly to PipeWire's permanent virtual
handset nodes (`whatsapp_handset_sink.monitor` / `whatsapp_mic_sink`).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from whatsapp_phone.ata.interface import (
    AnswerCommandEvent,
    ATAEventCallback,
    DialCommandEvent,
    DtmfCommandEvent,
    HandsetEvent,
    HandsetStatus,
    HangupCommandEvent,
)
from whatsapp_phone.ata.provisioning import read_dhcp_leases, read_ethernet_carrier
from whatsapp_phone.ata.sip_message import (
    CODEC_PCMA,
    CODEC_PCMU,
    DEFAULT_DTMF_PT,
    SipRequest,
    SipResponse,
    build_digest_authorization,
    build_digest_challenge,
    build_sdp,
    ensure_tag,
    generate_token,
    parse_contact_host_port,
    parse_contact_uri,
    parse_expires,
    parse_sdp,
    parse_sip_message,
    parse_tag,
    parse_uri_user,
    patch_via_for_response,
    sanitize_caller_name,
    sanitize_sip_user,
    select_codec,
    verify_digest_auth,
)
from whatsapp_phone.config import ATAConfig, AudioConfig
from whatsapp_phone.paths import resolve_release_root

logger = logging.getLogger(__name__)

SIP_REALM = "whatsapp-phone"


@dataclass(slots=True)
class _RegistrationState:
    user: str
    contact_uri: str
    ata_ip: str
    ata_port: int
    user_agent: str
    expires_at: float
    last_seen: float


@dataclass(slots=True)
class _SipDialog:
    direction: Literal["outbound_from_ata", "inbound_to_ata", "test_ring"]
    call_id: str
    from_header: str
    to_header: str
    local_tag: str
    remote_tag: str | None
    remote_addr: tuple[str, int]
    remote_contact: str
    via_headers: list[str]
    invite_cseq: int
    local_cseq: int = 1
    remote_rtp_ip: str | None = None
    remote_rtp_port: int | None = None
    local_rtp_port: int | None = None
    codec: str = CODEC_PCMA
    payload_type: int = 8
    dtmf_pt: int = DEFAULT_DTMF_PT
    answered: bool = False
    early_media_sent: bool = False
    cancel_sent: bool = False
    last_response: bytes | None = None
    retransmit_task: asyncio.Task[None] | None = field(default=None, repr=False)


class _SipUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, gateway: GrandstreamSIPGateway) -> None:
        self._gateway = gateway

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        task = asyncio.create_task(self._gateway._handle_datagram(data, addr))
        self._gateway._track_datagram_task(task)

    def error_received(self, exc: Exception) -> None:
        logger.warning("SIP UDP socket error: %s", exc)


class GrandstreamSIPGateway:
    """Direct-Ethernet SIP server + native RTP bridge for Grandstream HT801 v2."""

    def __init__(
        self,
        ata_config: ATAConfig,
        audio_config: AudioConfig,
        *,
        rtp_bridge_bin: Path | None = None,
        enable_rtp_bridge: bool = True,
    ) -> None:
        self.ata_config = ata_config
        self.audio_config = audio_config
        self.rtp_bridge_bin = rtp_bridge_bin or (
            resolve_release_root(__file__) / "native" / "rtp_bridge" / "wp-rtp-bridge"
        )
        self._enable_rtp_bridge = enable_rtp_bridge

        self._callback: ATAEventCallback | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._bound_port: int = ata_config.sip_port

        self._registration: _RegistrationState | None = None
        self._dialog: _SipDialog | None = None
        self._cancelling_dialogs: dict[str, tuple[_SipDialog, float]] = {}
        self._test_ring_dialog: _SipDialog | None = None
        self._test_ring_task: asyncio.Task[None] | None = None
        self._datagram_tasks: set[asyncio.Task[None]] = set()
        self._sip_lock = asyncio.Lock()

        self._nonces: dict[str, float] = {}
        self._rtp_proc: asyncio.subprocess.Process | None = None
        self._rtp_ready: bool = False
        self._rtp_stdout_task: asyncio.Task[None] | None = None
        self._rtp_stderr_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._next_rtp_port: int = ata_config.rtp_port_min
        self._options_cseq: int = 1
        self._pending_options_call_id: str | None = None
        self._missed_options: int = 0
        self._notify_cseq: int = 1
        self._pending_notify_call_id: str | None = None
        self._pending_notify_future: asyncio.Future[SipResponse] | None = None
        self._notify_lock = asyncio.Lock()

        self._ethernet_link_up: bool = False
        self._dhcp_lease_ip: str | None = None
        self._dhcp_lease_mac: str | None = None
        self._stopping: bool = False

    def set_event_callback(self, callback: ATAEventCallback) -> None:
        self._callback = callback

    def _track_datagram_task(self, task: asyncio.Task[None]) -> None:
        self._datagram_tasks.add(task)

        def _done(t: asyncio.Task[None]) -> None:
            self._datagram_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.exception("Unhandled error in SIP datagram handler", exc_info=exc)

        task.add_done_callback(_done)

    def _is_allowed_sip_peer(self, ip_str: str) -> bool:
        """Accept SIP packets only from the direct-Ethernet ATA subnet or loopback."""
        try:
            peer = ipaddress.ip_address(ip_str)
            if peer.is_loopback:
                return True
            ata_net = ipaddress.ip_network(f"{self.ata_config.server_ip}/24", strict=False)
            return peer in ata_net
        except ValueError:
            return False

    @property
    def bound_port(self) -> int:
        return self._bound_port

    async def start(self) -> None:
        self._stopping = False
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _SipUdpProtocol(self),
            local_addr=(self.ata_config.sip_bind_host, self.ata_config.sip_port),
        )
        self._transport = transport
        sockname = transport.get_extra_info("sockname")
        if isinstance(sockname, tuple) and len(sockname) >= 2:
            self._bound_port = int(sockname[1])

        await self.refresh_link_status()
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        logger.info(
            "Grandstream HT801 v2 SIP gateway listening on %s:%d (advertised=%s, user=%s)",
            self.ata_config.sip_bind_host,
            self._bound_port,
            self.ata_config.server_ip,
            self.ata_config.sip_user,
        )

    async def stop(self) -> None:
        self._stopping = True
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._keepalive_task
            self._keepalive_task = None

        if self._test_ring_task is not None:
            self._test_ring_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._test_ring_task
            self._test_ring_task = None

        for task in list(self._datagram_tasks):
            task.cancel()
        if self._datagram_tasks:
            await asyncio.gather(*list(self._datagram_tasks), return_exceptions=True)
            self._datagram_tasks.clear()

        await self.notify_call_ended()
        await self.close_audio()

        if self._transport is not None:
            self._transport.close()
            self._transport = None

    async def refresh_link_status(self) -> HandsetStatus:
        self._ethernet_link_up = read_ethernet_carrier(self.ata_config.ethernet_interface)
        leases = read_dhcp_leases(self.ata_config.dhcp_lease_file)
        if leases:
            # Prefer lease matching active SIP registration IP if present, else newest lease
            reg_ip = self._registration.ata_ip if self._registration else None
            chosen = next((lease for lease in leases if lease.ip == reg_ip), leases[-1])
            self._dhcp_lease_ip = chosen.ip
            self._dhcp_lease_mac = chosen.mac
        else:
            self._dhcp_lease_ip = None
            self._dhcp_lease_mac = None
        return self.status()

    def status(self) -> HandsetStatus:
        reg = self._registration
        now = time.monotonic()
        registered = reg is not None and reg.expires_at > now
        if not registered and reg is not None:
            self._registration = None
            reg = None

        codec = None
        if self._dialog is not None:
            codec = self._dialog.codec.upper()

        device_name: str | None = None
        if reg is not None:
            device_name = reg.user_agent or "Grandstream HT801 v2"
        elif self._dhcp_lease_ip is not None:
            device_name = f"Grandstream HT801 v2 ({self._dhcp_lease_ip})"

        return HandsetStatus(
            connected=registered,
            registered=registered,
            media_active=(
                self._rtp_proc is not None
                and self._rtp_proc.returncode is None
                and self._rtp_ready
            ),
            device_name=device_name,
            ata_ip=reg.ata_ip if reg else self._dhcp_lease_ip,
            ata_mac=self._dhcp_lease_mac,
            sip_user=reg.user if reg else self.ata_config.sip_user,
            codec=codec,
            ethernet_link_up=self._ethernet_link_up,
            dhcp_lease_ip=self._dhcp_lease_ip,
            user_agent=reg.user_agent if reg else None,
        )

    # --- CallOrchestrator -> ATA Signaling ---

    async def notify_outgoing_dialing(self, number: str) -> None:
        dialog = self._dialog
        if dialog is None or dialog.direction != "outbound_from_ata":
            return
        if dialog.answered or dialog.early_media_sent:
            return
        await self._start_rtp_for_dialog(dialog)
        sdp = self._build_dialog_sdp(dialog)
        resp = SipResponse(
            status_code=183,
            reason="Session Progress",
            headers=[
                *[("Via", v) for v in dialog.via_headers],
                ("From", dialog.from_header),
                ("To", dialog.to_header),
                ("Call-ID", dialog.call_id),
                ("CSeq", f"{dialog.invite_cseq} INVITE"),
                ("Contact", f"<sip:{self.ata_config.sip_user}@{self._advertised_host_port()}>"),
                ("Content-Type", "application/sdp"),
            ],
            body=sdp,
        )
        dialog.early_media_sent = True
        dialog.last_response = resp.to_bytes()
        self._send_bytes(dialog.last_response, dialog.remote_addr)
        logger.info("Sent SIP 183 Session Progress (early media) to HT801 for %s", number)

    async def notify_outgoing_alerting(self, number: str) -> None:
        # Answer with 200 OK as soon as WhatsApp starts ringing so HT801 v2 exits
        # early-media (183) mode and unmutes its FXS microphone immediately.
        dialog = self._dialog
        if dialog is None or dialog.direction != "outbound_from_ata":
            return
        await self._start_rtp_for_dialog(dialog)
        if not dialog.answered:
            await self._send_200_ok_for_inbound_invite(dialog)
            logger.info("Sent SIP 200 OK to HT801 for alerting outgoing call %s", number)

    async def notify_call_active(self, number: str, *, incoming: bool) -> None:
        dialog = self._dialog
        if dialog is None:
            return
        await self._start_rtp_for_dialog(dialog)
        if not incoming and dialog.direction == "outbound_from_ata" and not dialog.answered:
            await self._send_200_ok_for_inbound_invite(dialog)
            logger.info("Sent SIP 200 OK to HT801 for active outgoing call %s", number)

    async def notify_incoming_ring(self, number: str, caller_name: str) -> None:
        reg = self._registration
        if reg is None or reg.expires_at <= time.monotonic():
            logger.warning("Cannot ring HT801 v2: ATA is not registered")
            return
        if self._dialog is not None:
            logger.warning("Replacing stale SIP dialog before incoming ring")
            await self.notify_call_ended()

        dialog = self._create_pi_originated_dialog(
            reg=reg,
            direction="inbound_to_ata",
            caller_number=number,
            caller_name=caller_name,
        )
        self._dialog = dialog
        self._send_invite(dialog)
        logger.info(
            "Sent SIP INVITE to HT801 v2 (%s:%d) for incoming call %s (%s)",
            reg.ata_ip,
            reg.ata_port,
            caller_name,
            number,
        )

    async def stop_ringing(self) -> None:
        dialog = self._dialog
        if dialog is not None and dialog.retransmit_task is not None:
            dialog.retransmit_task.cancel()
            dialog.retransmit_task = None

    async def notify_call_ended(self) -> None:
        dialog = self._dialog
        self._dialog = None
        await self.close_audio()

        if dialog is None:
            return
        if dialog.retransmit_task is not None:
            dialog.retransmit_task.cancel()
            dialog.retransmit_task = None

        if dialog.direction == "outbound_from_ata":
            if dialog.answered:
                self._send_bye(dialog)
            else:
                resp = SipResponse(
                    status_code=480,
                    reason="Temporarily Unavailable",
                    headers=[
                        *[("Via", v) for v in dialog.via_headers],
                        ("From", dialog.from_header),
                        ("To", dialog.to_header),
                        ("Call-ID", dialog.call_id),
                        ("CSeq", f"{dialog.invite_cseq} INVITE"),
                    ],
                )
                self._send_bytes(resp.to_bytes(), dialog.remote_addr)
        elif dialog.direction == "inbound_to_ata":
            if dialog.answered:
                self._send_bye(dialog)
            elif not dialog.cancel_sent:
                dialog.cancel_sent = True
                self._prune_cancelling_dialogs()
                # Retain briefly so late 487 Request Terminated responses get properly ACKed
                self._cancelling_dialogs[dialog.call_id] = (dialog, time.monotonic() + 32.0)
                self._send_cancel(dialog)

    async def open_audio_for_prompt(self) -> None:
        dialog = self._dialog
        if dialog is None:
            return
        await self._start_rtp_for_dialog(dialog)
        if dialog.direction == "outbound_from_ata" and not dialog.answered:
            await self._send_200_ok_for_inbound_invite(dialog)
            # Brief settle delay so HT801 v2 opens its FXS RTP receive path
            await asyncio.sleep(0.15)

    async def close_audio(self) -> None:
        for task_attr in ("_rtp_stdout_task", "_rtp_stderr_task"):
            task: asyncio.Task[None] | None = getattr(self, task_attr)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                setattr(self, task_attr, None)

        proc = self._rtp_proc
        self._rtp_proc = None
        self._rtp_ready = False
        if proc is None:
            return
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()

    async def test_ring(self, duration_sec: float = 4.0) -> None:
        reg = self._registration
        if reg is None or reg.expires_at <= time.monotonic():
            logger.warning("Test ring requested while HT801 v2 is not registered")
            return
        if self._dialog is not None:
            logger.info("Ignoring test ring while a call is active")
            return

        if self._test_ring_task is not None:
            self._test_ring_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._test_ring_task

        dialog = self._create_pi_originated_dialog(
            reg=reg,
            direction="test_ring",
            caller_number="0000",
            caller_name="Test Ring",
        )
        self._test_ring_dialog = dialog
        self._send_invite(dialog)
        logger.info("Test ringing HT801 v2 for %.1fs", duration_sec)
        try:
            await asyncio.sleep(max(1.0, duration_sec))
        finally:
            active = self._test_ring_dialog
            self._test_ring_dialog = None
            if active is not None:
                if active.retransmit_task is not None:
                    active.retransmit_task.cancel()
                    active.retransmit_task = None
                if active.answered:
                    self._send_bye(active)
                elif not active.cancel_sent:
                    active.cancel_sent = True
                    self._send_cancel(active)

    async def request_reprovision(
        self,
        *,
        reboot: bool = False,
        timeout_sec: float = 3.0,
    ) -> bool:
        """Send SIP NOTIFY (Event: check-sync) so HT801 v2 re-fetches cfg.xml over HTTP.

        Automatically retries with RFC 2617 MD5 Digest Authorization if the HT801 v2
        challenges the NOTIFY with 401/407 (e.g. before <P4428>1</P4428> is applied).
        """
        reg = self._registration
        if reg is None or reg.expires_at <= time.monotonic():
            logger.warning("Cannot trigger HT801 v2 re-provision: ATA is not registered")
            return False
        if self._dialog is not None:
            logger.info("Deferring HT801 v2 re-provision while a call is active")
            return False

        event_hdr = "check-sync;reboot=true" if reboot else "check-sync"
        local_ip = self._resolve_local_ip_for_peer(reg.ata_ip)
        host_port = f"{local_ip}:{self._bound_port}"
        call_id = f"sync-{generate_token(6)}@{local_ip}"
        from_hdr = f"<sip:whatsapp-phone@{local_ip}>;tag={generate_token(6)}"
        to_hdr = f"<sip:{reg.user}@{reg.ata_ip}>"
        dest = (reg.ata_ip, reg.ata_port)

        async with self._notify_lock:
            resp = await self._send_notify_and_wait(
                uri=reg.contact_uri,
                host_port=host_port,
                from_hdr=from_hdr,
                to_hdr=to_hdr,
                call_id=call_id,
                event_hdr=event_hdr,
                dest=dest,
                timeout_sec=timeout_sec,
            )
            if resp is None:
                logger.warning("HT801 v2 did not respond to SIP NOTIFY (%s)", event_hdr)
                return False

            if resp.status_code in {401, 407}:
                challenge_hdr = (
                    resp.get_header("www-authenticate")
                    or resp.get_header("proxy-authenticate")
                    or ""
                )
                auth_header_name = (
                    "Proxy-Authorization" if resp.status_code == 407 else "Authorization"
                )
                auth_val = build_digest_authorization(
                    challenge_hdr,
                    method="NOTIFY",
                    username=reg.user or self.ata_config.sip_user,
                    password=self.ata_config.sip_password,
                    uri=reg.contact_uri,
                )
                if auth_val is None:
                    logger.warning(
                        "HT801 v2 challenged SIP NOTIFY with %d but Digest header was unparseable",
                        resp.status_code,
                    )
                    return False
                resp = await self._send_notify_and_wait(
                    uri=reg.contact_uri,
                    host_port=host_port,
                    from_hdr=from_hdr,
                    to_hdr=to_hdr,
                    call_id=call_id,
                    event_hdr=event_hdr,
                    dest=dest,
                    timeout_sec=timeout_sec,
                    extra_headers=[(auth_header_name, auth_val)],
                )
                if resp is None:
                    logger.warning("HT801 v2 did not respond to authenticated SIP NOTIFY")
                    return False

            if 200 <= resp.status_code < 300:
                logger.info(
                    "HT801 v2 accepted SIP NOTIFY (%s) with %d %s",
                    event_hdr,
                    resp.status_code,
                    resp.reason,
                )
                return True

            logger.warning(
                "HT801 v2 rejected SIP NOTIFY (%s) with %d %s",
                event_hdr,
                resp.status_code,
                resp.reason,
            )
            return False

    async def _send_notify_and_wait(
        self,
        *,
        uri: str,
        host_port: str,
        from_hdr: str,
        to_hdr: str,
        call_id: str,
        event_hdr: str,
        dest: tuple[str, int],
        timeout_sec: float,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> SipResponse | None:
        self._notify_cseq += 1
        branch = f"z9hG4bK{generate_token(8)}"
        headers: list[tuple[str, str]] = [
            ("Via", f"SIP/2.0/UDP {host_port};branch={branch};rport"),
            ("Max-Forwards", "70"),
            ("From", from_hdr),
            ("To", to_hdr),
            ("Call-ID", call_id),
            ("CSeq", f"{self._notify_cseq} NOTIFY"),
            ("Contact", f"<sip:whatsapp-phone@{host_port}>"),
            ("Event", event_hdr),
            ("Subscription-State", "terminated"),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        req = SipRequest(method="NOTIFY", uri=uri, headers=headers)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[SipResponse] = loop.create_future()
        self._pending_notify_call_id = call_id
        self._pending_notify_future = fut
        try:
            self._send_bytes(req.to_bytes(), dest)
            return await asyncio.wait_for(fut, timeout=timeout_sec)
        except TimeoutError:
            return None
        finally:
            if self._pending_notify_future is fut:
                self._pending_notify_future = None
                self._pending_notify_call_id = None

    # --- Incoming SIP Datagram Dispatch ---

    async def _handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self._is_allowed_sip_peer(addr[0]):
            logger.warning("Ignoring SIP datagram from non-ATA source %s:%d", addr[0], addr[1])
            return

        msg = parse_sip_message(data)
        if msg is None:
            return

        if self._registration is not None and addr[0] == self._registration.ata_ip:
            self._registration.last_seen = time.monotonic()
            self._missed_options = 0

        if isinstance(msg, SipRequest):
            await self._handle_request(msg, addr)
        else:
            await self._handle_response(msg, addr)

    async def _handle_request(self, req: SipRequest, addr: tuple[str, int]) -> None:
        method = req.method
        if method == "REGISTER":
            self._handle_register(req, addr)
        elif method == "OPTIONS":
            self._handle_options(req, addr)
        elif method == "INVITE":
            await self._handle_inbound_invite(req, addr)
        elif method == "ACK":
            self._handle_ack(req)
        elif method == "CANCEL":
            await self._handle_cancel(req, addr)
        elif method == "BYE":
            await self._handle_bye(req, addr)
        elif method == "INFO":
            await self._handle_info(req, addr)
        else:
            self._send_simple_response(req, addr, 405, "Method Not Allowed")

    def _handle_register(self, req: SipRequest, addr: tuple[str, int]) -> None:
        src_ip, src_port = addr
        user = (
            parse_uri_user(req.to_header)
            or parse_uri_user(req.from_header)
            or self.ata_config.sip_user
        )

        # Only enforce user/password auth if a SIP password is explicitly configured.
        # On the isolated direct-Ethernet cable, passwordless registration works out of the box
        # regardless of what SIP User ID the HT801 v2 is configured with.
        if self.ata_config.sip_password:
            if user != self.ata_config.sip_user:
                logger.warning(
                    "Rejecting SIP REGISTER for unknown user %r (expected %r)",
                    user,
                    self.ata_config.sip_user,
                )
                self._send_simple_response(req, addr, 403, "Forbidden")
                return
            auth = req.get_header("authorization") or ""
            self._prune_nonces()
            if not verify_digest_auth(
                auth,
                method="REGISTER",
                expected_user=self.ata_config.sip_user,
                password=self.ata_config.sip_password,
                realm=SIP_REALM,
                valid_nonces=set(self._nonces),
            ):
                nonce = generate_token(12)
                self._nonces[nonce] = time.monotonic() + 120.0
                via_list = self._response_vias(req, src_ip, src_port)
                resp = SipResponse(
                    status_code=401,
                    reason="Unauthorized",
                    headers=[
                        *[("Via", v) for v in via_list],
                        ("From", req.from_header),
                        ("To", ensure_tag(req.to_header, generate_token(6))),
                        ("Call-ID", req.call_id),
                        ("CSeq", req.get_header("cseq") or "1 REGISTER"),
                        ("WWW-Authenticate", build_digest_challenge(SIP_REALM, nonce)),
                    ],
                )
                self._send_bytes(resp.to_bytes(), addr)
                return

        expires = parse_expires(req, default_sec=120)
        default_uri = f"sip:{user}@{src_ip}:{src_port}"
        contact_hdr = req.get_header("contact") or f"<{default_uri}>"
        contact_uri = parse_contact_uri(contact_hdr) or default_uri
        host_port = parse_contact_host_port(contact_hdr, default_port=src_port)
        ata_ip, ata_port = host_port if host_port else (src_ip, src_port)
        # Prefer actual UDP peer IP if contact advertises 0.0.0.0
        if ata_ip in {"0.0.0.0", ""}:
            ata_ip = src_ip
        user_agent = req.get_header("user-agent") or "Grandstream HT801 v2"

        now = time.monotonic()
        if expires == 0:
            logger.info("HT801 v2 unregistered (%s:%d)", ata_ip, ata_port)
            self._registration = None
        else:
            was_registered = self._registration is not None
            self._registration = _RegistrationState(
                user=user,
                contact_uri=contact_uri,
                ata_ip=ata_ip,
                ata_port=ata_port,
                user_agent=user_agent,
                expires_at=now + expires + 15.0,
                last_seen=now,
            )
            self._missed_options = 0
            if not was_registered:
                logger.info(
                    "Grandstream HT801 v2 registered: user=%s addr=%s:%d ua=%r expires=%ds",
                    user,
                    ata_ip,
                    ata_port,
                    user_agent,
                    expires,
                )

        via_list = self._response_vias(req, src_ip, src_port)
        resp = SipResponse(
            status_code=200,
            reason="OK",
            headers=[
                *[("Via", v) for v in via_list],
                ("From", req.from_header),
                ("To", ensure_tag(req.to_header, generate_token(6))),
                ("Call-ID", req.call_id),
                ("CSeq", req.get_header("cseq") or "1 REGISTER"),
                ("Contact", f"<{contact_uri}>;expires={expires}"),
                ("Expires", str(expires)),
            ],
        )
        self._send_bytes(resp.to_bytes(), addr)

    def _handle_options(self, req: SipRequest, addr: tuple[str, int]) -> None:
        if self._registration is not None and addr[0] == self._registration.ata_ip:
            self._registration.last_seen = time.monotonic()
        self._send_simple_response(
            req,
            addr,
            200,
            "OK",
            extra_headers=[("Allow", "INVITE, ACK, CANCEL, BYE, OPTIONS, REGISTER, INFO")],
        )

    async def _handle_inbound_invite(self, req: SipRequest, addr: tuple[str, int]) -> None:
        src_ip, src_port = addr
        cseq_num, _ = req.cseq

        async with self._sip_lock:
            # Retransmitted INVITE for existing dialog -> re-send last response
            if self._dialog is not None and self._dialog.call_id == req.call_id:
                if self._dialog.last_response is not None:
                    self._send_bytes(self._dialog.last_response, addr)
                return

            if self._dialog is not None:
                self._send_simple_response(req, addr, 486, "Busy Here")
                return

            dialed_digits = parse_uri_user(req.uri) or parse_uri_user(req.to_header)
            if not dialed_digits:
                self._send_simple_response(req, addr, 404, "Not Found")
                return

            offer = parse_sdp(req.body)
            if offer is None:
                self._send_simple_response(req, addr, 488, "Not Acceptable Here")
                return

            codec, payload_type = select_codec(offer.payload_types, self.audio_config.rtp_codec)
            dtmf_pt = offer.dtmf_pt if offer.dtmf_pt is not None else DEFAULT_DTMF_PT
            via_list = self._response_vias(req, src_ip, src_port)
            local_tag = generate_token(6)
            to_hdr = ensure_tag(req.to_header, local_tag)
            remote_contact = (
                parse_contact_uri(req.get_header("contact") or "")
                or f"sip:{self.ata_config.sip_user}@{src_ip}:{src_port}"
            )

            # Learn the directly connected HT801 v2 endpoint if it placed a call before REGISTER
            if self._registration is None and not self.ata_config.sip_password:
                from_user = parse_uri_user(req.from_header) or self.ata_config.sip_user
                now = time.monotonic()
                self._registration = _RegistrationState(
                    user=from_user,
                    contact_uri=remote_contact,
                    ata_ip=src_ip,
                    ata_port=src_port,
                    user_agent=req.get_header("user-agent") or "Grandstream HT801 v2",
                    expires_at=now + 300.0,
                    last_seen=now,
                )

            # Immediately reply 100 Trying to stop INVITE retransmissions
            trying = SipResponse(
                status_code=100,
                reason="Trying",
                headers=[
                    *[("Via", v) for v in via_list],
                    ("From", req.from_header),
                    ("To", req.to_header),
                    ("Call-ID", req.call_id),
                    ("CSeq", f"{cseq_num} INVITE"),
                ],
            )
            self._send_bytes(trying.to_bytes(), addr)

            self._dialog = _SipDialog(
                direction="outbound_from_ata",
                call_id=req.call_id,
                from_header=req.from_header,
                to_header=to_hdr,
                local_tag=local_tag,
                remote_tag=parse_tag(req.from_header),
                remote_addr=addr,
                remote_contact=remote_contact,
                via_headers=via_list,
                invite_cseq=cseq_num,
                remote_rtp_ip=offer.ip,
                remote_rtp_port=offer.port,
                codec=codec,
                payload_type=payload_type,
                dtmf_pt=dtmf_pt,
                last_response=trying.to_bytes(),
            )
        logger.info(
            "HT801 v2 INVITE digits=%r rtp=%s:%d codec=%s",
            dialed_digits,
            offer.ip,
            offer.port,
            codec.upper(),
        )
        # Emit outside _sip_lock so CANCEL/BYE/REGISTER are never blocked by dialing
        await self._emit(DialCommandEvent(digits=dialed_digits))

    def _handle_ack(self, req: SipRequest) -> None:
        if (
            self._dialog is not None
            and self._dialog.call_id == req.call_id
            and self._dialog.retransmit_task is not None
        ):
            self._dialog.retransmit_task.cancel()
            self._dialog.retransmit_task = None

    async def _handle_cancel(self, req: SipRequest, addr: tuple[str, int]) -> None:
        self._send_simple_response(req, addr, 200, "OK")
        dialog = self._dialog
        if dialog is None or dialog.call_id != req.call_id:
            return
        terminated = SipResponse(
            status_code=487,
            reason="Request Terminated",
            headers=[
                *[("Via", v) for v in dialog.via_headers],
                ("From", dialog.from_header),
                ("To", dialog.to_header),
                ("Call-ID", dialog.call_id),
                ("CSeq", f"{dialog.invite_cseq} INVITE"),
            ],
        )
        self._send_bytes(terminated.to_bytes(), dialog.remote_addr)
        self._dialog = None
        await self.close_audio()
        logger.info("HT801 v2 cancelled outgoing call (SIP CANCEL)")
        await self._emit(HangupCommandEvent())

    async def _handle_bye(self, req: SipRequest, addr: tuple[str, int]) -> None:
        self._send_simple_response(req, addr, 200, "OK")

        if self._test_ring_dialog is not None and self._test_ring_dialog.call_id == req.call_id:
            self._test_ring_dialog = None
            return

        dialog = self._dialog
        if dialog is None or dialog.call_id != req.call_id:
            return
        if dialog.retransmit_task is not None:
            dialog.retransmit_task.cancel()
            dialog.retransmit_task = None
        self._dialog = None
        await self.close_audio()
        logger.info("HT801 v2 hung up (SIP BYE)")
        await self._emit(HangupCommandEvent())

    async def _handle_info(self, req: SipRequest, addr: tuple[str, int]) -> None:
        self._send_simple_response(req, addr, 200, "OK")
        ctype = (req.get_header("content-type") or "").lower()
        if "dtmf-relay" in ctype:
            for line in req.body.splitlines():
                if line.lower().startswith("signal="):
                    tone = line.split("=", 1)[1].strip()
                    if tone:
                        await self._emit(DtmfCommandEvent(tone=tone[0]))
                    break

    async def _handle_response(self, resp: SipResponse, addr: tuple[str, int]) -> None:
        _, method = resp.cseq

        # OPTIONS keepalive response
        if method == "OPTIONS" and resp.call_id == self._pending_options_call_id:
            self._pending_options_call_id = None
            self._missed_options = 0
            if self._registration is not None:
                self._registration.last_seen = time.monotonic()
            return

        # NOTIFY check-sync response
        if method == "NOTIFY" and resp.call_id == self._pending_notify_call_id:
            fut = self._pending_notify_future
            if fut is not None and not fut.done():
                fut.set_result(resp)
            return

        # Test ring responses (isolated from CallOrchestrator)
        if self._test_ring_dialog is not None and resp.call_id == self._test_ring_dialog.call_id:
            await self._handle_pi_invite_response(self._test_ring_dialog, resp, is_test_ring=True)
            return

        # Late final responses (e.g. 487 Request Terminated) for a recently cancelled INVITE
        self._prune_cancelling_dialogs()
        cancelling = self._cancelling_dialogs.get(resp.call_id)
        if cancelling is not None and method == "INVITE" and resp.status_code >= 200:
            c_dialog, _ = cancelling
            remote_tag = parse_tag(resp.to_header)
            if remote_tag:
                c_dialog.remote_tag = remote_tag
                c_dialog.to_header = resp.to_header
            self._send_ack_for_pi_invite(c_dialog, is_2xx=(200 <= resp.status_code < 300))
            if 200 <= resp.status_code < 300:
                self._send_bye(c_dialog)
            self._cancelling_dialogs.pop(resp.call_id, None)
            return

        dialog = self._dialog
        if dialog is None or resp.call_id != dialog.call_id:
            return
        if method == "INVITE" and dialog.direction == "inbound_to_ata":
            await self._handle_pi_invite_response(dialog, resp, is_test_ring=False)

    async def _handle_pi_invite_response(
        self,
        dialog: _SipDialog,
        resp: SipResponse,
        *,
        is_test_ring: bool,
    ) -> None:
        code = resp.status_code
        remote_tag = parse_tag(resp.to_header)
        if remote_tag:
            dialog.remote_tag = remote_tag
            dialog.to_header = resp.to_header

        if 100 <= code < 200:
            # Provisional response received -> stop INVITE retransmissions
            if dialog.retransmit_task is not None:
                dialog.retransmit_task.cancel()
                dialog.retransmit_task = None
            return

        if dialog.retransmit_task is not None:
            dialog.retransmit_task.cancel()
            dialog.retransmit_task = None

        # Always ACK final responses (2xx uses fresh branch; 3xx-6xx reuses INVITE branch)
        self._send_ack_for_pi_invite(dialog, is_2xx=(200 <= code < 300))

        if 200 <= code < 300:
            if dialog.answered:
                return
            dialog.answered = True
            if is_test_ring:
                # User picked up during Test Ring -> hang up cleanly right away
                self._send_bye(dialog)
                self._test_ring_dialog = None
                return

            offer = parse_sdp(resp.body)
            if offer is not None:
                dialog.remote_rtp_ip = offer.ip
                dialog.remote_rtp_port = offer.port
                dialog.codec, dialog.payload_type = select_codec(
                    offer.payload_types, self.audio_config.rtp_codec
                )
                if offer.dtmf_pt is not None:
                    dialog.dtmf_pt = offer.dtmf_pt
            await self._start_rtp_for_dialog(dialog)
            logger.info("HT801 v2 answered incoming call (200 OK); emitting AnswerCommandEvent")
            await self._emit(AnswerCommandEvent())
            return

        # 3xx-6xx failure / decline / cancel completed
        if is_test_ring:
            self._test_ring_dialog = None
            return

        was_cancelled = dialog.cancel_sent
        self._dialog = None
        await self.close_audio()
        if not was_cancelled:
            logger.info("HT801 v2 rejected incoming call with SIP %d %s", code, resp.reason)
            await self._emit(HangupCommandEvent())

    # --- SIP Sending & Dialog Helpers ---

    def _create_pi_originated_dialog(
        self,
        *,
        reg: _RegistrationState,
        direction: Literal["inbound_to_ata", "test_ring"],
        caller_number: str,
        caller_name: str,
    ) -> _SipDialog:
        local_tag = generate_token(6)
        call_id = f"{generate_token(8)}@{self.ata_config.server_ip}"
        branch = f"z9hG4bK{generate_token(8)}"
        via = f"SIP/2.0/UDP {self._advertised_host_port()};branch={branch};rport"
        display = sanitize_caller_name(caller_name)
        user_part = sanitize_sip_user(caller_number)
        from_hdr = f'"{display}" <sip:{user_part}@{self.ata_config.server_ip}>;tag={local_tag}'
        to_hdr = f"<sip:{reg.user}@{reg.ata_ip}>"
        codec = CODEC_PCMU if self.audio_config.rtp_codec == CODEC_PCMU else CODEC_PCMA
        pt = 0 if codec == CODEC_PCMU else 8
        return _SipDialog(
            direction=direction,
            call_id=call_id,
            from_header=from_hdr,
            to_header=to_hdr,
            local_tag=local_tag,
            remote_tag=None,
            remote_addr=(reg.ata_ip, reg.ata_port),
            remote_contact=reg.contact_uri,
            via_headers=[via],
            invite_cseq=1,
            local_cseq=1,
            local_rtp_port=self._allocate_rtp_port(),
            codec=codec,
            payload_type=pt,
        )

    def _send_invite(self, dialog: _SipDialog) -> None:
        if dialog.local_rtp_port is None:
            dialog.local_rtp_port = self._allocate_rtp_port()
        codecs = (
            (CODEC_PCMU, CODEC_PCMA)
            if self.audio_config.rtp_codec == CODEC_PCMU
            else (CODEC_PCMA, CODEC_PCMU)
        )
        sdp = build_sdp(
            local_ip=self._resolve_local_ip_for_peer(dialog.remote_addr[0]),
            local_port=dialog.local_rtp_port,
            codecs=codecs,
            dtmf_pt=dialog.dtmf_pt,
        )
        caller_uri = dialog.from_header.split(";tag=", 1)[0]
        req = SipRequest(
            method="INVITE",
            uri=dialog.remote_contact,
            headers=[
                ("Via", dialog.via_headers[0]),
                ("Max-Forwards", "70"),
                ("From", dialog.from_header),
                ("To", dialog.to_header),
                ("Call-ID", dialog.call_id),
                ("CSeq", f"{dialog.invite_cseq} INVITE"),
                ("Contact", f"<sip:whatsapp-phone@{self._advertised_host_port()}>"),
                ("P-Asserted-Identity", caller_uri),
                ("Content-Type", "application/sdp"),
            ],
            body=sdp,
        )
        payload = req.to_bytes()
        self._send_bytes(payload, dialog.remote_addr)

        async def _on_invite_timeout() -> None:
            if (
                dialog.direction == "inbound_to_ata"
                and self._dialog is dialog
                and not dialog.answered
            ):
                logger.warning(
                    "HT801 v2 did not respond to incoming INVITE (%s); clearing dialog",
                    dialog.call_id,
                )
                self._dialog = None
                await self.close_audio()
                await self._emit(HangupCommandEvent())

        dialog.retransmit_task = asyncio.create_task(
            self._retransmit_loop(
                payload,
                dialog.remote_addr,
                on_exhausted=_on_invite_timeout if dialog.direction == "inbound_to_ata" else None,
            )
        )

    def _send_ack_for_pi_invite(self, dialog: _SipDialog, *, is_2xx: bool = True) -> None:
        # RFC 3261 §17.1.1.3: ACK for non-2xx MUST reuse exact top Via branch from INVITE
        if is_2xx or not dialog.via_headers:
            branch = f"z9hG4bK{generate_token(8)}"
            via = f"SIP/2.0/UDP {self._advertised_host_port()};branch={branch};rport"
        else:
            via = dialog.via_headers[0]
        req = SipRequest(
            method="ACK",
            uri=dialog.remote_contact,
            headers=[
                ("Via", via),
                ("Max-Forwards", "70"),
                ("From", dialog.from_header),
                ("To", dialog.to_header),
                ("Call-ID", dialog.call_id),
                ("CSeq", f"{dialog.invite_cseq} ACK"),
            ],
        )
        self._send_bytes(req.to_bytes(), dialog.remote_addr)

    def _send_cancel(self, dialog: _SipDialog) -> None:
        # RFC 3261: CANCEL must use the EXACT same top Via branch and CSeq number as INVITE
        req = SipRequest(
            method="CANCEL",
            uri=dialog.remote_contact,
            headers=[
                ("Via", dialog.via_headers[0]),
                ("Max-Forwards", "70"),
                ("From", dialog.from_header),
                ("To", dialog.to_header.split(";tag=", 1)[0]),
                ("Call-ID", dialog.call_id),
                ("CSeq", f"{dialog.invite_cseq} CANCEL"),
            ],
        )
        self._send_bytes(req.to_bytes(), dialog.remote_addr)

    def _send_bye(self, dialog: _SipDialog) -> None:
        dialog.local_cseq += 1
        branch = f"z9hG4bK{generate_token(8)}"
        # Swap From/To if dialog was initiated by the ATA
        if dialog.direction == "outbound_from_ata":
            from_hdr = dialog.to_header
            to_hdr = dialog.from_header
        else:
            from_hdr = dialog.from_header
            to_hdr = dialog.to_header

        req = SipRequest(
            method="BYE",
            uri=dialog.remote_contact,
            headers=[
                ("Via", f"SIP/2.0/UDP {self._advertised_host_port()};branch={branch};rport"),
                ("Max-Forwards", "70"),
                ("From", from_hdr),
                ("To", to_hdr),
                ("Call-ID", dialog.call_id),
                ("CSeq", f"{dialog.local_cseq} BYE"),
            ],
        )
        self._send_bytes(req.to_bytes(), dialog.remote_addr)

    async def _send_200_ok_for_inbound_invite(self, dialog: _SipDialog) -> None:
        sdp = self._build_dialog_sdp(dialog)
        resp = SipResponse(
            status_code=200,
            reason="OK",
            headers=[
                *[("Via", v) for v in dialog.via_headers],
                ("From", dialog.from_header),
                ("To", dialog.to_header),
                ("Call-ID", dialog.call_id),
                ("CSeq", f"{dialog.invite_cseq} INVITE"),
                ("Contact", f"<sip:{self.ata_config.sip_user}@{self._advertised_host_port()}>"),
                ("Content-Type", "application/sdp"),
            ],
            body=sdp,
        )
        payload = resp.to_bytes()
        dialog.answered = True
        dialog.last_response = payload
        self._send_bytes(payload, dialog.remote_addr)
        if dialog.retransmit_task is not None:
            dialog.retransmit_task.cancel()
        dialog.retransmit_task = asyncio.create_task(
            self._retransmit_loop(payload, dialog.remote_addr)
        )

    def _send_simple_response(
        self,
        req: SipRequest,
        addr: tuple[str, int],
        status_code: int,
        reason: str,
        *,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        via_list = self._response_vias(req, addr[0], addr[1])
        headers = [
            *[("Via", v) for v in via_list],
            ("From", req.from_header),
            ("To", ensure_tag(req.to_header, generate_token(6))),
            ("Call-ID", req.call_id),
            ("CSeq", req.get_header("cseq") or f"1 {req.method}"),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        resp = SipResponse(status_code=status_code, reason=reason, headers=headers)
        self._send_bytes(resp.to_bytes(), addr)

    def _build_dialog_sdp(self, dialog: _SipDialog) -> str:
        if dialog.local_rtp_port is None:
            dialog.local_rtp_port = self._allocate_rtp_port()
        return build_sdp(
            local_ip=self._resolve_local_ip_for_peer(dialog.remote_addr[0]),
            local_port=dialog.local_rtp_port,
            codecs=(dialog.codec,),
            dtmf_pt=dialog.dtmf_pt,
        )

    def _resolve_local_ip_for_peer(self, peer_ip: str) -> str:
        """Resolve local IPv4 routed toward the HT801 v2, falling back to configured server_ip."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((peer_ip, 5060))
                local_ip = str(probe.getsockname()[0])
                if local_ip and not local_ip.startswith("127.") and local_ip != "0.0.0.0":
                    return local_ip
        except OSError:
            pass
        return self.ata_config.server_ip

    def _response_vias(self, req: SipRequest, src_ip: str, src_port: int) -> list[str]:
        vias = req.via_headers
        if not vias:
            return []
        return [patch_via_for_response(vias[0], src_ip, src_port), *vias[1:]]

    def _advertised_host_port(self) -> str:
        return f"{self.ata_config.server_ip}:{self._bound_port}"

    def _send_bytes(self, payload: bytes, addr: tuple[str, int]) -> None:
        if self._transport is not None:
            self._transport.sendto(payload, addr)

    async def _retransmit_loop(
        self,
        payload: bytes,
        addr: tuple[str, int],
        *,
        on_exhausted: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        delay = 0.5
        try:
            for _ in range(4):
                await asyncio.sleep(delay)
                self._send_bytes(payload, addr)
                delay = min(4.0, delay * 2.0)
            if on_exhausted is not None:
                await on_exhausted()
        except asyncio.CancelledError:
            return

    def _prune_cancelling_dialogs(self) -> None:
        now = time.monotonic()
        expired = [cid for cid, (_d, exp) in self._cancelling_dialogs.items() if exp <= now]
        for cid in expired:
            del self._cancelling_dialogs[cid]

    def _prune_nonces(self) -> None:
        now = time.monotonic()
        expired = [n for n, exp in self._nonces.items() if exp <= now]
        for n in expired:
            del self._nonces[n]

    def _allocate_rtp_port(self) -> int:
        lo = self.ata_config.rtp_port_min
        hi = self.ata_config.rtp_port_max
        span = max(2, hi - lo)
        for _ in range(span):
            port = self._next_rtp_port
            self._next_rtp_port = lo + ((port - lo + 2) % span)
            if port % 2 != 0:
                port += 1
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                try:
                    sock.bind((self.ata_config.sip_bind_host, port))
                    return port
                except OSError:
                    continue
        return lo

    # --- Native RTP Bridge Subprocess ---

    async def _start_rtp_for_dialog(self, dialog: _SipDialog) -> None:
        if not self._enable_rtp_bridge:
            return
        if self._rtp_proc is not None and self._rtp_proc.returncode is None:
            return
        if not dialog.remote_rtp_ip or not dialog.remote_rtp_port:
            logger.warning("Cannot start RTP bridge: remote RTP endpoint unknown")
            return
        if dialog.local_rtp_port is None:
            dialog.local_rtp_port = self._allocate_rtp_port()

        if not self.rtp_bridge_bin.is_file():
            logger.warning("wp-rtp-bridge binary not found at %s", self.rtp_bridge_bin)
            return

        cmd = [
            str(self.rtp_bridge_bin),
            "--bind-ip",
            self.ata_config.sip_bind_host,
            "--local-port",
            str(dialog.local_rtp_port),
            "--remote-ip",
            dialog.remote_rtp_ip,
            "--remote-port",
            str(dialog.remote_rtp_port),
            "--codec",
            dialog.codec,
            "--dtmf-pt",
            str(dialog.dtmf_pt),
            "--sink-monitor",
            f"{self.audio_config.virtual_sink}.monitor",
            "--source",
            self.audio_config.virtual_mic_sink,
        ]
        logger.info("Starting wp-rtp-bridge: %s", " ".join(cmd))
        self._rtp_ready = False
        self._rtp_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._rtp_stdout_task = asyncio.create_task(self._read_rtp_stdout(self._rtp_proc))
        self._rtp_stderr_task = asyncio.create_task(self._read_rtp_stderr(self._rtp_proc))

    async def _read_rtp_stdout(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="ignore").strip()
                if text.startswith("DTMF:") and len(text) >= 6:
                    tone = text[5]
                    await self._emit(DtmfCommandEvent(tone=tone))
        except asyncio.CancelledError:
            return

    async def _read_rtp_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="ignore").strip()
                if not text:
                    continue
                if text.startswith("INFO PA streams ready"):
                    self._rtp_ready = True
                    logger.info("wp-rtp-bridge: %s", text)
                elif text.startswith("STATS "):
                    logger.debug("wp-rtp-bridge: %s", text)
                else:
                    logger.info("wp-rtp-bridge: %s", text)
        except asyncio.CancelledError:
            return
        finally:
            if self._rtp_proc is proc:
                self._rtp_ready = False
                if proc.returncode is not None and proc.returncode != 0 and not self._stopping:
                    logger.warning(
                        "wp-rtp-bridge exited unexpectedly with code %d", proc.returncode
                    )

    # --- Periodic Keepalive & Link Monitoring ---

    async def _keepalive_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(self.ata_config.options_interval_sec)
                await self.refresh_link_status()
                reg = self._registration
                if reg is None:
                    continue
                now = time.monotonic()
                if reg.expires_at <= now:
                    logger.warning("HT801 v2 SIP registration expired")
                    self._registration = None
                    continue

                if self._pending_options_call_id is not None:
                    self._missed_options += 1
                    if self._missed_options >= 3:
                        logger.warning(
                            "HT801 v2 missed %d SIP OPTIONS keepalives; marking disconnected",
                            self._missed_options,
                        )
                        self._registration = None
                        self._pending_options_call_id = None
                        self._missed_options = 0
                        continue

                self._options_cseq += 1
                call_id = f"opt-{generate_token(6)}@{self.ata_config.server_ip}"
                branch = f"z9hG4bK{generate_token(8)}"
                self._pending_options_call_id = call_id
                via_hdr = f"SIP/2.0/UDP {self._advertised_host_port()};branch={branch};rport"
                from_hdr = (
                    f"<sip:whatsapp-phone@{self.ata_config.server_ip}>;tag={generate_token(6)}"
                )
                req = SipRequest(
                    method="OPTIONS",
                    uri=reg.contact_uri,
                    headers=[
                        ("Via", via_hdr),
                        ("Max-Forwards", "70"),
                        ("From", from_hdr),
                        ("To", f"<sip:{reg.user}@{reg.ata_ip}>"),
                        ("Call-ID", call_id),
                        ("CSeq", f"{self._options_cseq} OPTIONS"),
                        ("Contact", f"<sip:whatsapp-phone@{self._advertised_host_port()}>"),
                    ],
                )
                self._send_bytes(req.to_bytes(), (reg.ata_ip, reg.ata_port))
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Error in HT801 v2 SIP keepalive loop")

    async def _emit(self, event: HandsetEvent) -> None:
        if self._callback is not None:
            await self._callback(event)

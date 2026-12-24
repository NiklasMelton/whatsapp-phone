"""Abstract interface and event types for the Grandstream HT801 v2 ATA backend."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class DialCommandEvent:
    digits: str


@dataclass(frozen=True, slots=True)
class RedialCommandEvent:
    pass


@dataclass(frozen=True, slots=True)
class AnswerCommandEvent:
    pass


@dataclass(frozen=True, slots=True)
class HangupCommandEvent:
    pass


@dataclass(frozen=True, slots=True)
class DtmfCommandEvent:
    tone: str


HandsetEvent = (
    DialCommandEvent
    | RedialCommandEvent
    | AnswerCommandEvent
    | HangupCommandEvent
    | DtmfCommandEvent
)

ATAEventCallback = Callable[[HandsetEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class HandsetStatus:
    connected: bool
    registered: bool
    media_active: bool
    device_name: str | None = None
    ata_ip: str | None = None
    ata_mac: str | None = None
    sip_user: str | None = None
    codec: str | None = None
    ethernet_link_up: bool = False
    dhcp_lease_ip: str | None = None
    user_agent: str | None = None


class ATABackend(Protocol):
    def set_event_callback(self, callback: ATAEventCallback) -> None:
        ...

    async def start(self) -> None:
        ...

    async def stop(self) -> None:
        ...

    def status(self) -> HandsetStatus:
        ...

    async def refresh_link_status(self) -> HandsetStatus:
        """Refresh Ethernet carrier and DHCP lease status for the directly connected ATA."""
        ...

    async def notify_outgoing_dialing(self, number: str) -> None:
        """Send SIP 183 Session Progress with SDP and start RTP bridge for early audio."""
        ...

    async def notify_outgoing_alerting(self, number: str) -> None:
        """Notify ATA that remote party is alerting (keeps early media open)."""
        ...

    async def notify_call_active(self, number: str, *, incoming: bool) -> None:
        """Establish active SIP dialog (200 OK for outgoing) and ensure RTP bridge is running."""
        ...

    async def notify_incoming_ring(self, number: str, caller_name: str) -> None:
        """Send SIP INVITE with Caller ID to ring the analog telephone on the HT801 v2."""
        ...

    async def stop_ringing(self) -> None:
        """Stop ringing state without tearing down an answered call."""
        ...

    async def notify_call_ended(self) -> None:
        """Send SIP BYE / CANCEL / final error response and tear down the RTP bridge."""
        ...

    async def open_audio_for_prompt(self) -> None:
        """Answer pending SIP INVITE with 200 OK and open RTP audio for offline prompts."""
        ...

    async def close_audio(self) -> None:
        """Stop the active RTP audio bridge."""
        ...

    async def test_ring(self, duration_sec: float = 4.0) -> None:
        """Briefly ring the physical landline phone from the Web UI 'Test Ring' button."""
        ...

    async def request_reprovision(self, *, reboot: bool = False) -> bool:
        """Send SIP NOTIFY (Event: check-sync) so the HT801 v2 re-fetches cfg.xml."""
        ...

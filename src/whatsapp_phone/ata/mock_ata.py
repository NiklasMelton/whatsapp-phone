"""Deterministic in-memory mock Grandstream HT801 v2 backend for testing & --mock mode."""

from __future__ import annotations

import asyncio

from whatsapp_phone.ata.interface import (
    AnswerCommandEvent,
    ATAEventCallback,
    DialCommandEvent,
    DtmfCommandEvent,
    HandsetEvent,
    HandsetStatus,
    HangupCommandEvent,
    RedialCommandEvent,
)


class MockATABackend:
    """Simulates a directly connected Grandstream HT801 v2 SIP/RTP ATA."""

    def __init__(
        self,
        *,
        connected: bool = True,
        ata_ip: str = "10.77.0.10",
        ata_mac: str = "C0:74:AD:11:22:33",
        sip_user: str = "1001",
    ) -> None:
        self._callback: ATAEventCallback | None = None
        self._connected = connected
        self._ata_ip = ata_ip
        self._ata_mac = ata_mac
        self._sip_user = sip_user
        self.media_active = False
        self.ringing = False
        self.last_incoming_caller: tuple[str, str] | None = None
        self.signal_log: list[str] = []
        self.test_ring_count = 0
        self.reprovision_count = 0

    def set_event_callback(self, callback: ATAEventCallback) -> None:
        self._callback = callback

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self.media_active = False
        self.ringing = False

    async def refresh_link_status(self) -> HandsetStatus:
        return self.status()

    def status(self) -> HandsetStatus:
        return HandsetStatus(
            connected=self._connected,
            registered=self._connected,
            media_active=self.media_active,
            device_name="Grandstream HT801 v2 (Mock)" if self._connected else None,
            ata_ip=self._ata_ip if self._connected else None,
            ata_mac=self._ata_mac if self._connected else None,
            sip_user=self._sip_user,
            codec="PCMA" if self.media_active else None,
            ethernet_link_up=self._connected,
            dhcp_lease_ip=self._ata_ip if self._connected else None,
            user_agent="Grandstream HT801 V2 1.0.5.7 (Mock)" if self._connected else None,
        )

    # --- Test helpers for injecting handset events ---

    async def simulate_dial(self, digits: str) -> None:
        await self._emit(DialCommandEvent(digits=digits))

    async def simulate_redial(self) -> None:
        await self._emit(RedialCommandEvent())

    async def simulate_answer(self) -> None:
        self.ringing = False
        self.media_active = True
        await self._emit(AnswerCommandEvent())

    async def simulate_hangup(self) -> None:
        self.ringing = False
        self.media_active = False
        await self._emit(HangupCommandEvent())

    async def simulate_dtmf(self, tone: str) -> None:
        await self._emit(DtmfCommandEvent(tone=tone))

    async def _emit(self, event: HandsetEvent) -> None:
        if self._callback is not None:
            await self._callback(event)

    # --- ATABackend signaling methods ---

    async def notify_outgoing_dialing(self, number: str) -> None:
        self.media_active = True
        self.signal_log.append(f"183_PROGRESS:{number}")

    async def notify_outgoing_alerting(self, number: str) -> None:
        self.signal_log.append(f"ALERTING:{number}")

    async def notify_call_active(self, number: str, *, incoming: bool) -> None:
        self.ringing = False
        self.media_active = True
        self.signal_log.append(f"200_OK:{'in' if incoming else 'out'}:{number}")

    async def notify_incoming_ring(self, number: str, caller_name: str) -> None:
        self.ringing = True
        self.last_incoming_caller = (number, caller_name)
        self.signal_log.append(f"INVITE:{number}:{caller_name}")

    async def stop_ringing(self) -> None:
        self.ringing = False
        self.signal_log.append("STOP_RINGING")

    async def notify_call_ended(self) -> None:
        self.ringing = False
        self.media_active = False
        self.signal_log.append("CALL_ENDED")

    async def open_audio_for_prompt(self) -> None:
        self.media_active = True
        self.signal_log.append("PROMPT_AUDIO_OPEN")

    async def close_audio(self) -> None:
        self.media_active = False
        self.signal_log.append("AUDIO_CLOSED")

    async def test_ring(self, duration_sec: float = 4.0) -> None:
        self.test_ring_count += 1
        self.ringing = True
        self.signal_log.append("TEST_RING")
        await asyncio.sleep(min(0.05, duration_sec))
        self.ringing = False

    async def request_reprovision(self, *, reboot: bool = False) -> bool:
        if not self._connected:
            return False
        self.reprovision_count += 1
        self.signal_log.append("NOTIFY_CHECK_SYNC_REBOOT" if reboot else "NOTIFY_CHECK_SYNC")
        return True

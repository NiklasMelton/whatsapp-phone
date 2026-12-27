"""In-memory mock WhatsApp controller for CI/macOS end-to-end testing."""

from __future__ import annotations

import asyncio

from whatsapp_phone.whatsapp.interface import (
    CallAttemptResult,
    WhatsAppCallConnectedEvent,
    WhatsAppCallEndedEvent,
    WhatsAppEvent,
    WhatsAppEventCallback,
    WhatsAppIncomingCallEvent,
    WhatsAppLinkState,
    WhatsAppLinkStateChangedEvent,
    WhatsAppStatus,
)
from whatsapp_phone.whatsapp.selectors import SelectorBundle, load_selectors


class MockWhatsAppController:
    """Deterministic simulator for WhatsApp Web calling and linking flows."""

    def __init__(self, *, linked: bool = True) -> None:
        self._callback: WhatsAppEventCallback | None = None
        self._link_state = (
            WhatsAppLinkState.LINKED if linked else WhatsAppLinkState.NEEDS_LINK
        )
        self._cdp_connected = True
        self.invalid_numbers: set[str] = set()
        self.failing_numbers: set[str] = set()
        self.dial_delay_sec: float = 0.0
        self.answer_delay_sec: float = 0.0
        self.placed_calls: list[str] = []
        self.answered_count: int = 0
        self.declined_count: int = 0
        self.ended_count: int = 0
        self.muted: bool = False
        self.answer_succeeds: bool = True
        self.active_call_peer: str | None = None
        self.pairing_code: str = "ABCD-1234"
        self.qr_png_bytes: bytes | None = b"\x89PNG\r\n\x1a\nmock-qr"
        self.selectors: SelectorBundle = load_selectors()
        self.selector_warnings: list[str] = []
        self.reload_count: int = 0
        self.disconnect_count: int = 0

    def set_event_callback(self, callback: WhatsAppEventCallback) -> None:
        self._callback = callback

    async def start(self) -> None:
        self._cdp_connected = True

    async def stop(self) -> None:
        self._cdp_connected = False

    def status(self) -> WhatsAppStatus:
        return WhatsAppStatus(
            link_state=self._link_state,
            cdp_connected=self._cdp_connected,
            selector_source=self.selectors.source,
            selector_warnings=tuple(self.selector_warnings),
        )

    def reload_selectors(self, bundle: SelectorBundle) -> None:
        self.selectors = bundle

    async def reload_page(self) -> bool:
        self.reload_count += 1
        return True

    async def disconnect_account(self) -> bool:
        self.disconnect_count += 1
        self.active_call_peer = None
        await self.set_link_state(WhatsAppLinkState.NEEDS_LINK)
        return True

    async def set_link_state(self, state: WhatsAppLinkState) -> None:
        self._link_state = state
        await self._emit(WhatsAppLinkStateChangedEvent(state=state))

    async def place_voice_call(self, e164_phone: str) -> CallAttemptResult:
        if self._link_state != WhatsAppLinkState.LINKED:
            return CallAttemptResult.NOT_LINKED
        if self.dial_delay_sec > 0:
            await asyncio.sleep(self.dial_delay_sec)
        self.placed_calls.append(e164_phone)
        if e164_phone in self.invalid_numbers:
            return CallAttemptResult.NOT_ON_WHATSAPP
        if e164_phone in self.failing_numbers:
            return CallAttemptResult.FAILED
        self.active_call_peer = e164_phone
        return CallAttemptResult.RINGING

    async def answer_incoming_call(self) -> bool:
        if self.answer_delay_sec > 0:
            await asyncio.sleep(self.answer_delay_sec)
        if not self.answer_succeeds:
            return False
        self.answered_count += 1
        return True

    async def decline_incoming_call(self) -> bool:
        self.declined_count += 1
        self.active_call_peer = None
        return True

    async def end_call(self) -> bool:
        self.ended_count += 1
        self.active_call_peer = None
        return True

    async def set_muted(self, muted: bool) -> bool:
        self.muted = muted
        return True

    async def request_phone_pairing_code(self, e164_phone: str) -> str:
        if not e164_phone.startswith("+"):
            raise ValueError("Phone number must be in E.164 format")
        return self.pairing_code

    async def get_qr_code_png(self) -> bytes | None:
        if self._link_state == WhatsAppLinkState.LINKED:
            return None
        return self.qr_png_bytes

    # Test simulation helpers
    async def simulate_incoming_call(
        self,
        caller_name: str,
        caller_number: str = "",
        *,
        is_video: bool = False,
    ) -> None:
        self.active_call_peer = caller_number or caller_name
        await self._emit(
            WhatsAppIncomingCallEvent(
                caller_name=caller_name,
                caller_number=caller_number,
                is_video=is_video,
            )
        )

    async def simulate_remote_answer(self) -> None:
        await self._emit(WhatsAppCallConnectedEvent())

    async def simulate_remote_hangup(self, reason: str = "remote_hangup") -> None:
        self.active_call_peer = None
        await self._emit(WhatsAppCallEndedEvent(reason=reason))

    async def _emit(self, event: WhatsAppEvent) -> None:
        if self._callback is not None:
            await self._callback(event)

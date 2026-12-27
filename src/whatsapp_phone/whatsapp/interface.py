"""Abstract interface and events for the WhatsApp Web controller."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from whatsapp_phone.whatsapp.selectors import SelectorBundle


class WhatsAppLinkState(StrEnum):
    DISCONNECTED = "disconnected"
    LOADING = "loading"
    NEEDS_LINK = "needs_link"
    LINKED = "linked"
    CONFLICT_USE_HERE = "conflict_use_here"


class CallAttemptResult(StrEnum):
    RINGING = "ringing"
    CONNECTED = "connected"
    NOT_ON_WHATSAPP = "not_on_whatsapp"
    NOT_LINKED = "not_linked"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class WhatsAppStatus:
    link_state: WhatsAppLinkState
    cdp_connected: bool
    last_error: str | None = None
    selector_source: str = "bundled"
    selector_warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WhatsAppIncomingCallEvent:
    caller_name: str
    caller_number: str = ""
    is_video: bool = False


@dataclass(frozen=True, slots=True)
class WhatsAppCallConnectedEvent:
    pass


@dataclass(frozen=True, slots=True)
class WhatsAppCallEndedEvent:
    reason: str = "ended"


@dataclass(frozen=True, slots=True)
class WhatsAppLinkStateChangedEvent:
    state: WhatsAppLinkState


WhatsAppEvent = (
    WhatsAppIncomingCallEvent
    | WhatsAppCallConnectedEvent
    | WhatsAppCallEndedEvent
    | WhatsAppLinkStateChangedEvent
)

WhatsAppEventCallback = Callable[[WhatsAppEvent], Awaitable[None]]


class WhatsAppController(Protocol):
    def set_event_callback(self, callback: WhatsAppEventCallback) -> None:
        ...

    async def start(self) -> None:
        ...

    async def stop(self) -> None:
        ...

    def status(self) -> WhatsAppStatus:
        ...

    async def place_voice_call(self, e164_phone: str) -> CallAttemptResult:
        ...

    async def answer_incoming_call(self) -> bool:
        ...

    async def decline_incoming_call(self) -> bool:
        ...

    async def end_call(self) -> bool:
        ...

    async def set_muted(self, muted: bool) -> bool:
        ...

    async def request_phone_pairing_code(self, e164_phone: str) -> str:
        """Initiate 'Link with phone number' and return the 8-character pairing code."""
        ...

    async def get_qr_code_png(self) -> bytes | None:
        """Capture current WhatsApp Web QR code PNG bytes for the Web UI."""
        ...

    def reload_selectors(self, bundle: SelectorBundle) -> None:
        """Hot-reload externalized DOM selectors without restarting the service."""
        ...

    async def reload_page(self) -> bool:
        """Safely reload the WhatsApp Web browser tab (maintenance / recovery)."""
        ...

    async def disconnect_account(self) -> bool:
        """Log out / unlink the currently linked WhatsApp Web account."""
        ...

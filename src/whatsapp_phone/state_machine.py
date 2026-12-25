"""Central deterministic Call Orchestrator Finite State Machine.

Single source of truth bridging Grandstream HT801 v2 ATA events, WhatsApp Web
call events, service codes (*0#, **999#), offline voice prompts, and updater
call-idle gating.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from whatsapp_phone.ata.interface import (
    AnswerCommandEvent,
    ATABackend,
    DialCommandEvent,
    DtmfCommandEvent,
    HandsetEvent,
    HangupCommandEvent,
    RedialCommandEvent,
)
from whatsapp_phone.audio import PromptPlayer, StatusAnnouncement, VoicePrompt
from whatsapp_phone.config import AppConfig
from whatsapp_phone.speed_dial import (
    DialKind,
    DialResolution,
    SpeedDialStore,
    resolve_dial_input,
)
from whatsapp_phone.whatsapp.interface import (
    CallAttemptResult,
    WhatsAppCallConnectedEvent,
    WhatsAppCallEndedEvent,
    WhatsAppController,
    WhatsAppEvent,
    WhatsAppIncomingCallEvent,
    WhatsAppLinkState,
    WhatsAppLinkStateChangedEvent,
)

logger = logging.getLogger(__name__)


class CallState(StrEnum):
    IDLE = "idle"
    PLAYING_PROMPT = "playing_prompt"
    OUTGOING_DIALING = "outgoing_dialing"
    OUTGOING_RINGING = "outgoing_ringing"
    INCOMING_RINGING = "incoming_ringing"
    IN_CALL = "in_call"


@dataclass(frozen=True, slots=True)
class NetworkSnapshot:
    wifi_connected: bool
    ip_address: str | None = None
    ssid: str | None = None
    ap_mode: bool = False


@dataclass(frozen=True, slots=True)
class CallSnapshot:
    state: CallState
    peer_name: str | None = None
    peer_number: str | None = None
    last_dialed_number: str | None = None
    last_dialed_name: str | None = None
    muted: bool = False
    is_video: bool = False

    @property
    def busy_for_update(self) -> bool:
        """Updater must NEVER restart the appliance unless completely IDLE."""
        return self.state != CallState.IDLE


NetworkProvider = Callable[[], NetworkSnapshot]
NetworkRefreshProvider = Callable[[], Awaitable[NetworkSnapshot]]
WiFiSetupTrigger = Callable[[], Awaitable[bool | None]]


class CallOrchestrator:
    """Coordinates Grandstream HT801 v2 ATA, WhatsApp Web controller, and voice prompts."""

    def __init__(
        self,
        *,
        config: AppConfig,
        speed_dial: SpeedDialStore,
        ata: ATABackend,
        whatsapp: WhatsAppController,
        prompts: PromptPlayer,
        network_provider: NetworkProvider | None = None,
        network_refresh_provider: NetworkRefreshProvider | None = None,
        on_wifi_setup_requested: WiFiSetupTrigger | None = None,
        connecting_prompt_delay_sec: float = 1.0,
        video_answer_prompt_delay_sec: float = 0.15,
        voice_answer_prompt_delay_sec: float = 1.2,
    ) -> None:
        self.config = config
        self.speed_dial = speed_dial
        self.ata = ata
        self.whatsapp = whatsapp
        self.prompts = prompts
        self._network_provider = network_provider or (
            lambda: NetworkSnapshot(wifi_connected=True, ip_address="127.0.0.1")
        )
        self._network_refresh_provider = network_refresh_provider
        self._on_wifi_setup_requested = on_wifi_setup_requested
        self._connecting_prompt_delay_sec = max(0.0, connecting_prompt_delay_sec)
        self._video_answer_prompt_delay_sec = max(0.0, video_answer_prompt_delay_sec)
        self._voice_answer_prompt_delay_sec = max(0.0, voice_answer_prompt_delay_sec)

        self._state = CallState.IDLE
        self._peer_name: str | None = None
        self._peer_number: str | None = None
        self._peer_is_video: bool = False
        self._last_dialed: DialResolution | None = None
        self._muted: bool = False
        self._generation: int = 0
        self._lock = asyncio.Lock()
        self._transient_prompt_task: asyncio.Task[None] | None = None
        self._transient_prompt_playing: bool = False

        self.ata.set_event_callback(self.handle_ata_event)
        self.whatsapp.set_event_callback(self.handle_whatsapp_event)

    def snapshot(self) -> CallSnapshot:
        return CallSnapshot(
            state=self._state,
            peer_name=self._peer_name,
            peer_number=self._peer_number,
            last_dialed_number=self._last_dialed.e164 if self._last_dialed else None,
            last_dialed_name=self._last_dialed.display_name if self._last_dialed else None,
            muted=self._muted,
            is_video=self._peer_is_video,
        )

    @property
    def state(self) -> CallState:
        return self._state

    @property
    def is_busy_for_update(self) -> bool:
        return self._state != CallState.IDLE

    async def handle_ata_event(self, event: HandsetEvent) -> None:
        if isinstance(event, DialCommandEvent):
            await self._on_handset_dial(event.digits)
        elif isinstance(event, RedialCommandEvent):
            await self._on_handset_redial()
        elif isinstance(event, AnswerCommandEvent):
            await self._on_handset_answer()
        elif isinstance(event, HangupCommandEvent):
            await self._on_handset_hangup()
        elif isinstance(event, DtmfCommandEvent):
            logger.debug("Handset DTMF during state=%s: %s", self._state, event.tone)

    async def handle_whatsapp_event(self, event: WhatsAppEvent) -> None:
        if isinstance(event, WhatsAppIncomingCallEvent):
            await self._on_whatsapp_incoming(event)
        elif isinstance(event, WhatsAppCallConnectedEvent):
            await self._on_whatsapp_connected()
        elif isinstance(event, WhatsAppCallEndedEvent):
            await self._on_whatsapp_ended(event.reason)
        elif (
            isinstance(event, WhatsAppLinkStateChangedEvent)
            and event.state == WhatsAppLinkState.DISCONNECTED
        ):
            await self._on_whatsapp_ended("browser_disconnected")

    async def _on_handset_dial(self, raw_digits: str) -> None:
        resolution = resolve_dial_input(
            raw_digits,
            self.speed_dial,
            default_country_code=self.config.default_country_code,
            smart_us_uk_ie=self.config.ata.smart_us_uk_ie_dialing,
        )
        logger.info("Handset dial %r -> %s (%s)", raw_digits, resolution.kind, resolution.e164)

        if resolution.kind == DialKind.EMERGENCY:
            logger.warning("Emergency number %r dialed; playing unsupported warning", raw_digits)
            await self._play_offline_prompt(VoicePrompt.EMERGENCY_NOT_SUPPORTED)
            return

        if resolution.kind == DialKind.SERVICE_STATUS:
            await self._run_status_announcement()
            return

        if resolution.kind == DialKind.SERVICE_WIFI_SETUP:
            await self._run_wifi_setup_service_code()
            return

        if resolution.kind == DialKind.INVALID or not resolution.e164:
            await self._play_offline_prompt(VoicePrompt.INVALID_NUMBER)
            return

        await self._initiate_outgoing_call(resolution)

    async def _on_handset_redial(self) -> None:
        if self._last_dialed is None or not self._last_dialed.e164:
            logger.info("Redial requested with no previous call")
            await self._play_offline_prompt(VoicePrompt.INVALID_NUMBER)
            return
        logger.info("Redialing last number %s", self._last_dialed.e164)
        await self._initiate_outgoing_call(self._last_dialed)

    async def _initiate_outgoing_call(self, resolution: DialResolution) -> None:
        assert resolution.e164 is not None
        net = self._network_provider()
        if not net.wifi_connected and self._network_refresh_provider is not None:
            # Re-check live Wi-Fi status before refusing a call due to a stale boot cache
            with contextlib.suppress(Exception):
                net = await self._network_refresh_provider()
        if not net.wifi_connected:
            await self._play_offline_prompt(VoicePrompt.NO_INTERNET)
            return

        wa_status = self.whatsapp.status()
        if wa_status.link_state != WhatsAppLinkState.LINKED:
            await self._play_offline_prompt(VoicePrompt.WHATSAPP_NOT_LINKED)
            return

        async with self._lock:
            if self._state != CallState.IDLE:
                logger.warning("Ignoring dial in non-IDLE state %s", self._state)
                return
            self._generation += 1
            my_gen = self._generation
            self._state = CallState.OUTGOING_DIALING
            self._peer_number = resolution.e164
            self._peer_name = resolution.display_name or resolution.e164
            self._last_dialed = resolution
            self._muted = False

        t0 = asyncio.get_running_loop().time()
        # Start WhatsApp dialing immediately in parallel with ATA early-media / RTP setup
        dial_task = asyncio.create_task(self.whatsapp.place_voice_call(resolution.e164))
        try:
            await self.ata.notify_outgoing_dialing(resolution.e164)
            if not dial_task.done():
                self._start_transient_prompt(
                    expected_gen=my_gen,
                    prompt=VoicePrompt.CONNECTING,
                    delay_sec=self._connecting_prompt_delay_sec,
                    expected_states={CallState.OUTGOING_DIALING},
                )
            result = await dial_task
        except Exception:
            if not dial_task.done():
                dial_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await dial_task
            logger.exception("Unexpected error placing WhatsApp call to %s", resolution.e164)
            result = CallAttemptResult.FAILED

        need_cancel_all_prompt = False
        need_cancel_pending_prompt = False
        fail_prompt: VoicePrompt | None = None
        async with self._lock:
            # Guard against user hanging up while WhatsApp Web was navigating
            if my_gen != self._generation:
                logger.info("Call generation %d superseded during dial; aborting", my_gen)
                if result in {CallAttemptResult.RINGING, CallAttemptResult.CONNECTED}:
                    await self.whatsapp.end_call()
                need_cancel_all_prompt = True
            elif self._state == CallState.IN_CALL:
                # MutationObserver may already have advanced state to IN_CALL while
                # place_voice_call() was returning after clicking Voice call.
                need_cancel_all_prompt = True
            elif self._state != CallState.OUTGOING_DIALING:
                need_cancel_all_prompt = True
            else:
                elapsed = asyncio.get_running_loop().time() - t0
                if result == CallAttemptResult.RINGING:
                    self._state = CallState.OUTGOING_RINGING
                    logger.info(
                        "Outgoing call to %s reached alerting in %.2fs", resolution.e164, elapsed
                    )
                    await self.ata.notify_outgoing_alerting(resolution.e164)
                    # Cancel delayed "Connecting" if not yet started; let an already-speaking
                    # ~0.7s clip finish cleanly rather than chopping mid-syllable.
                    need_cancel_pending_prompt = True
                elif result == CallAttemptResult.CONNECTED:
                    self._state = CallState.IN_CALL
                    logger.info(
                        "Outgoing call to %s connected in %.2fs", resolution.e164, elapsed
                    )
                    await self.ata.notify_call_active(resolution.e164, incoming=False)
                    need_cancel_all_prompt = True
                else:
                    # Dial failed -> answer SIP dialog and play friendly offline prompt
                    self._state = CallState.PLAYING_PROMPT
                    prompt_map = {
                        CallAttemptResult.NOT_ON_WHATSAPP: VoicePrompt.NUMBER_NOT_ON_WHATSAPP,
                        CallAttemptResult.NOT_LINKED: VoicePrompt.WHATSAPP_NOT_LINKED,
                        CallAttemptResult.FAILED: VoicePrompt.CALL_FAILED,
                    }
                    fail_prompt = prompt_map[result]
                    need_cancel_all_prompt = True

        if need_cancel_all_prompt:
            await self._cancel_transient_prompt(cancel_if_playing=True)
        elif need_cancel_pending_prompt:
            await self._cancel_transient_prompt(cancel_if_playing=False)

        if fail_prompt is not None:
            await self.ata.open_audio_for_prompt()
            await self._finish_prompt_and_end(my_gen, fail_prompt)

    async def _on_handset_answer(self) -> None:
        async with self._lock:
            if self._state != CallState.INCOMING_RINGING:
                logger.info("Ignoring handset answer in state %s", self._state)
                return
            my_gen = self._generation
            peer_number = self._peer_number or ""
            is_video = self._peer_is_video

        logger.info(
            "Handset off-hook during incoming %s call; answering WhatsApp",
            "video" if is_video else "voice",
        )
        await self.ata.stop_ringing()
        answer_task = asyncio.create_task(self.whatsapp.answer_incoming_call())
        if is_video:
            self._start_transient_prompt(
                expected_gen=my_gen,
                prompt=VoicePrompt.ANSWERING_VIDEO_CALL,
                delay_sec=self._video_answer_prompt_delay_sec,
                expected_states={CallState.INCOMING_RINGING, CallState.IN_CALL},
            )
        elif not answer_task.done():
            self._start_transient_prompt(
                expected_gen=my_gen,
                prompt=VoicePrompt.CONNECTING,
                delay_sec=self._voice_answer_prompt_delay_sec,
                expected_states={CallState.INCOMING_RINGING},
            )
        try:
            answered = await answer_task
        except Exception:
            logger.exception("Error answering incoming WhatsApp call")
            answered = False

        superseded_answered = False
        failed_answer = False
        async with self._lock:
            if my_gen != self._generation:
                superseded_answered = answered
            elif answered:
                self._state = CallState.IN_CALL
                self._muted = False
                await self.ata.notify_call_active(peer_number, incoming=True)
            else:
                self._reset_to_idle_locked()
                failed_answer = True

        if superseded_answered:
            await self._cancel_transient_prompt(cancel_if_playing=True)
            logger.info(
                "Incoming call generation %d superseded during answer; ending call", my_gen
            )
            with contextlib.suppress(Exception):
                await self.whatsapp.end_call()
        elif failed_answer:
            await self._cancel_transient_prompt(cancel_if_playing=True)
            with contextlib.suppress(Exception):
                await self.whatsapp.decline_incoming_call()
            await self.ata.notify_call_ended()
        elif not is_video:
            await self._cancel_transient_prompt(cancel_if_playing=False)

    async def _on_handset_hangup(self) -> None:
        async with self._lock:
            prev_state = self._state
            self._generation += 1
            my_gen = self._generation
            self._reset_to_idle_locked()

        await self._cancel_transient_prompt(cancel_if_playing=True)
        if prev_state == CallState.PLAYING_PROMPT:
            await self.prompts.cancel_playback()
        if prev_state != CallState.IDLE:
            logger.info("Handset hangup from state %s", prev_state)
        if prev_state == CallState.INCOMING_RINGING:
            await self.whatsapp.decline_incoming_call()
        elif prev_state in {
            CallState.OUTGOING_DIALING,
            CallState.OUTGOING_RINGING,
            CallState.IN_CALL,
        }:
            await self.whatsapp.end_call()

        # Only tear down ATA if a new call hasn't started while WhatsApp was hanging up
        should_end_ata = False
        async with self._lock:
            should_end_ata = my_gen == self._generation
        if should_end_ata:
            await self.ata.notify_call_ended()

    async def _on_whatsapp_incoming(self, event: WhatsAppIncomingCallEvent) -> None:
        if not self.ata.status().registered:
            logger.warning(
                "Ignoring incoming WhatsApp call from %s: HT801 v2 is not registered",
                event.caller_name,
            )
            return
        async with self._lock:
            if self._state == CallState.INCOMING_RINGING:
                if event.is_video and not self._peer_is_video:
                    self._peer_is_video = True
                    logger.info("Upgraded incoming call from %s to video call", self._peer_name)
                return
            if self._state != CallState.IDLE:
                logger.info(
                    "Ignoring incoming WhatsApp call from %s while busy (%s)",
                    event.caller_name,
                    self._state,
                )
                return
            self._generation += 1
            self._state = CallState.INCOMING_RINGING
            caller_number = event.caller_number
            caller_name = event.caller_name
            if caller_number and (not caller_name or caller_name == caller_number):
                known = self.speed_dial.lookup_name_by_phone(
                    caller_number,
                    default_country_code=self.config.default_country_code,
                    smart_us_uk_ie=self.config.ata.smart_us_uk_ie_dialing,
                )
                if known:
                    caller_name = known
            self._peer_number = caller_number
            self._peer_name = caller_name or caller_number or "WhatsApp Caller"
            self._peer_is_video = event.is_video
            self._muted = False

        logger.info(
            "Incoming WhatsApp %s call from %s (%s); ringing landline phone via HT801 v2",
            "video" if event.is_video else "voice",
            self._peer_name,
            self._peer_number,
        )
        await self.ata.notify_incoming_ring(self._peer_number or "", self._peer_name or "")

    async def _on_whatsapp_connected(self) -> None:
        async with self._lock:
            if self._state not in {CallState.OUTGOING_DIALING, CallState.OUTGOING_RINGING}:
                return
            self._state = CallState.IN_CALL
            peer_number = self._peer_number or ""

        await self._cancel_transient_prompt(cancel_if_playing=True)
        await self.ata.notify_call_active(peer_number, incoming=False)

    async def _on_whatsapp_ended(self, reason: str) -> None:
        async with self._lock:
            if self._state not in {
                CallState.INCOMING_RINGING,
                CallState.OUTGOING_DIALING,
                CallState.OUTGOING_RINGING,
                CallState.IN_CALL,
            }:
                return
            logger.info("WhatsApp call ended (%s) from state %s", reason, self._state)
            self._generation += 1
            self._reset_to_idle_locked()

        await self._cancel_transient_prompt(cancel_if_playing=True)
        await self.ata.notify_call_ended()

    async def _play_offline_prompt(self, prompt: VoicePrompt) -> None:
        async with self._lock:
            if self._state != CallState.IDLE:
                return
            self._generation += 1
            my_gen = self._generation
            self._state = CallState.PLAYING_PROMPT

        await self._cancel_transient_prompt(cancel_if_playing=True)
        await self.ata.open_audio_for_prompt()
        await self._finish_prompt_and_end(my_gen, prompt)

    async def _finish_prompt_and_end(self, expected_gen: int, prompt: VoicePrompt) -> None:
        try:
            await self.prompts.play_prompt(prompt)
        finally:
            still_current = False
            async with self._lock:
                if expected_gen == self._generation:
                    self._reset_to_idle_locked()
                    still_current = True
            if still_current:
                await self.ata.notify_call_ended()

    async def _run_status_announcement(self) -> None:
        async with self._lock:
            if self._state != CallState.IDLE:
                return
            self._generation += 1
            my_gen = self._generation
            self._state = CallState.PLAYING_PROMPT

        net = self._network_provider()
        if self._network_refresh_provider is not None:
            with contextlib.suppress(Exception):
                net = await self._network_refresh_provider()
        wa_status = self.whatsapp.status()
        handset_status = self.ata.status()
        announcement = StatusAnnouncement(
            wifi_connected=net.wifi_connected,
            ip_address=net.ip_address,
            whatsapp_linked=(wa_status.link_state == WhatsAppLinkState.LINKED),
            handset_connected=handset_status.connected,
        )
        await self.ata.open_audio_for_prompt()
        try:
            await self.prompts.speak_status(announcement)
        finally:
            still_current = False
            async with self._lock:
                if my_gen == self._generation:
                    self._reset_to_idle_locked()
                    still_current = True
            if still_current:
                await self.ata.notify_call_ended()

    async def _run_wifi_setup_service_code(self) -> None:
        async with self._lock:
            if self._state != CallState.IDLE:
                return
            self._generation += 1
            my_gen = self._generation
            self._state = CallState.PLAYING_PROMPT

        # Answer SIP INVITE immediately so HT801 v2 does not time out while AP starts
        await self.ata.open_audio_for_prompt()
        ap_ok = True
        if self._on_wifi_setup_requested is not None:
            try:
                res = await self._on_wifi_setup_requested()
                if res is False:
                    ap_ok = False
            except Exception:
                logger.exception("Wi-Fi setup service code failed")
                ap_ok = False
        prompt = VoicePrompt.WIFI_SETUP_STARTED if ap_ok else VoicePrompt.CALL_FAILED
        await self._finish_prompt_and_end(my_gen, prompt)

    def _start_transient_prompt(
        self,
        *,
        expected_gen: int,
        prompt: VoicePrompt,
        delay_sec: float,
        expected_states: set[CallState],
    ) -> None:
        prev = self._transient_prompt_task
        if prev is not None and not prev.done():
            prev.cancel()
        self._transient_prompt_playing = False

        async def _runner() -> None:
            try:
                if delay_sec > 0:
                    await asyncio.sleep(delay_sec)
                async with self._lock:
                    if expected_gen != self._generation or self._state not in expected_states:
                        return
                    self._transient_prompt_playing = True
                logger.info("Playing transient call progress prompt: %s", prompt.value)
                await self.prompts.play_prompt(prompt)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Transient prompt %s failed", prompt.value)
            finally:
                self._transient_prompt_playing = False
                if self._transient_prompt_task is asyncio.current_task():
                    self._transient_prompt_task = None

        self._transient_prompt_task = asyncio.create_task(_runner())

    async def _cancel_transient_prompt(self, *, cancel_if_playing: bool) -> None:
        task = self._transient_prompt_task
        if task is None:
            return
        if not cancel_if_playing and self._transient_prompt_playing:
            return
        was_playing = self._transient_prompt_playing
        self._transient_prompt_task = None
        self._transient_prompt_playing = False
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if was_playing:
            with contextlib.suppress(Exception):
                await self.prompts.cancel_playback()

    def _reset_to_idle_locked(self) -> None:
        self._state = CallState.IDLE
        self._peer_name = None
        self._peer_number = None
        self._peer_is_video = False
        self._muted = False

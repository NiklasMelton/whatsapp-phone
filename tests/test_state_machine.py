"""End-to-end tests for the Call Orchestrator FSM with Grandstream HT801 v2 ATA backend."""

from __future__ import annotations

import asyncio
from pathlib import Path

from whatsapp_phone.ata.mock_ata import MockATABackend
from whatsapp_phone.audio import MockPromptPlayer, VoicePrompt
from whatsapp_phone.config import AppConfig
from whatsapp_phone.speed_dial import SpeedDialStore
from whatsapp_phone.state_machine import CallOrchestrator, CallState, NetworkSnapshot
from whatsapp_phone.whatsapp.interface import WhatsAppLinkState
from whatsapp_phone.whatsapp.mock_whatsapp import MockWhatsAppController


def _make_harness(
    tmp_path: Path,
    *,
    wifi_connected: bool = True,
    wa_linked: bool = True,
) -> tuple[
    CallOrchestrator,
    MockATABackend,
    MockWhatsAppController,
    MockPromptPlayer,
    SpeedDialStore,
    list[bool],
]:
    config = AppConfig()
    speed_dial = SpeedDialStore(tmp_path)
    speed_dial.upsert("1", "Niklas", "087 111 2222", default_country_code="+353")
    speed_dial.upsert("2", "NotOnWA", "087 999 0000", default_country_code="+353")

    ata = MockATABackend(connected=True)
    wa = MockWhatsAppController(linked=wa_linked)
    wa.invalid_numbers.add("+353879990000")
    prompts = MockPromptPlayer()
    wifi_setup_calls: list[bool] = []

    async def _trigger_wifi_setup() -> None:
        wifi_setup_calls.append(True)

    orchestrator = CallOrchestrator(
        config=config,
        speed_dial=speed_dial,
        ata=ata,
        whatsapp=wa,
        prompts=prompts,
        network_provider=lambda: NetworkSnapshot(
            wifi_connected=wifi_connected,
            ip_address="192.168.1.42" if wifi_connected else None,
            ssid="HomeWiFi" if wifi_connected else None,
        ),
        on_wifi_setup_requested=_trigger_wifi_setup,
    )
    return orchestrator, ata, wa, prompts, speed_dial, wifi_setup_calls


def test_outgoing_speed_dial_call_and_redial_lifecycle(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, wa, _prompts, _, _ = _make_harness(tmp_path)
        assert orch.state == CallState.IDLE
        assert orch.is_busy_for_update is False

        # Dial speed dial 1 from the analog phone via HT801 v2 SIP INVITE
        await ata.simulate_dial("1")
        assert wa.placed_calls == ["+353871112222"]
        assert orch.state == CallState.OUTGOING_RINGING
        assert orch.is_busy_for_update is True
        assert ata.media_active is True
        assert "183_PROGRESS:+353871112222" in ata.signal_log
        assert "ALERTING:+353871112222" in ata.signal_log

        # Remote answers
        await wa.simulate_remote_answer()
        assert orch.state == CallState.IN_CALL
        assert "200_OK:out:+353871112222" in ata.signal_log

        # User hangs up handset
        await ata.simulate_hangup()
        assert orch.state == CallState.IDLE
        assert orch.is_busy_for_update is False
        assert wa.ended_count == 1
        assert ata.media_active is False
        assert ata.signal_log[-1] == "CALL_ENDED"

        # Redial last number
        await ata.simulate_redial()
        assert wa.placed_calls == ["+353871112222", "+353871112222"]
        assert orch.state == CallState.OUTGOING_RINGING

        # Remote hangs up while ringing
        await wa.simulate_remote_hangup()
        assert orch.state == CallState.IDLE
        assert ata.media_active is False

    asyncio.run(_run())


def test_incoming_call_ring_caller_id_answer_and_decline(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, wa, _, _, _ = _make_harness(tmp_path)

        # Incoming call with phone number matching speed dial -> enriches name to "Niklas"
        await wa.simulate_incoming_call(caller_name="+353871112222", caller_number="+353871112222")
        assert orch.state == CallState.INCOMING_RINGING
        assert orch.is_busy_for_update is True
        assert ata.ringing is True
        assert ata.last_incoming_caller == ("+353871112222", "Niklas")
        assert "INVITE:+353871112222:Niklas" in ata.signal_log

        # Landline handset picked up -> HT801 sends 200 OK -> answers WhatsApp call
        await ata.simulate_answer()
        assert orch.state == CallState.IN_CALL
        assert wa.answered_count == 1
        assert ata.ringing is False
        assert ata.media_active is True

        # Remote ends call
        await wa.simulate_remote_hangup()
        assert orch.state == CallState.IDLE
        assert ata.media_active is False

        # Second incoming call declined / rejected by ATA
        await wa.simulate_incoming_call(caller_name="Spam Caller", caller_number="+447911123456")
        assert orch.state == CallState.INCOMING_RINGING
        await ata.simulate_hangup()
        assert orch.state == CallState.IDLE
        assert wa.declined_count == 1
        assert ata.ringing is False

    asyncio.run(_run())


def test_failed_incoming_answer_declines_and_resets_idle(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, wa, _, _, _ = _make_harness(tmp_path)
        wa.answer_succeeds = False

        await wa.simulate_incoming_call(caller_name="Mom", caller_number="+353871112222")
        assert orch.state == CallState.INCOMING_RINGING

        await ata.simulate_answer()
        assert orch.state == CallState.IDLE
        assert wa.answered_count == 0
        assert wa.declined_count == 1
        assert ata.signal_log[-1] == "CALL_ENDED"

    asyncio.run(_run())


def test_hangup_during_in_flight_incoming_answer_prevents_ghost_call(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, wa, _, _, _ = _make_harness(tmp_path)

        orig_answer = wa.answer_incoming_call

        async def _slow_answer() -> bool:
            await asyncio.sleep(0.05)
            return await orig_answer()

        wa.answer_incoming_call = _slow_answer  # type: ignore[method-assign]

        await wa.simulate_incoming_call(caller_name="Mom", caller_number="+353871112222")
        answer_task = asyncio.create_task(ata.simulate_answer())
        await asyncio.sleep(0.01)
        await ata.simulate_hangup()
        await answer_task

        assert orch.state == CallState.IDLE
        assert wa.ended_count >= 1

    asyncio.run(_run())


def test_hangup_during_in_flight_dial_prevents_ghost_call(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, wa, _, _, _ = _make_harness(tmp_path)
        wa.dial_delay_sec = 0.05

        dial_task = asyncio.create_task(ata.simulate_dial("1"))
        await asyncio.sleep(0.01)
        assert orch.state == CallState.OUTGOING_DIALING

        # User hangs up before WhatsApp finishes dialing
        await ata.simulate_hangup()
        await dial_task

        assert orch.state == CallState.IDLE
        assert ata.media_active is False
        assert wa.ended_count >= 1

    asyncio.run(_run())


def test_observer_connected_before_dial_returns_does_not_abort_call(tmp_path: Path) -> None:
    """Regression: MutationObserver firing active during place_voice_call must NOT hang up."""

    async def _run() -> None:
        orch, ata, wa, _, _, _ = _make_harness(tmp_path)
        wa.dial_delay_sec = 0.05

        dial_task = asyncio.create_task(ata.simulate_dial("1"))
        await asyncio.sleep(0.01)
        assert orch.state == CallState.OUTGOING_DIALING

        # Observer fires call-active before place_voice_call returns RINGING
        await wa.simulate_remote_answer()
        await dial_task

        assert orch.state == CallState.IN_CALL
        assert wa.ended_count == 0
        assert ata.media_active is True

    asyncio.run(_run())


def test_offline_prompts_for_unlinked_offline_and_not_on_whatsapp(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1. Number not on WhatsApp
        orch, ata, _, prompts, _, _ = _make_harness(tmp_path)
        await ata.simulate_dial("2")
        assert prompts.played_prompts == [VoicePrompt.NUMBER_NOT_ON_WHATSAPP]
        assert "PROMPT_AUDIO_OPEN" in ata.signal_log
        assert orch.state == CallState.IDLE
        assert ata.media_active is False

        # 2. WhatsApp not linked
        orch2, ata2, wa2, prompts2, _, _ = _make_harness(tmp_path, wa_linked=False)
        assert wa2.status().link_state == WhatsAppLinkState.NEEDS_LINK
        await ata2.simulate_dial("1")
        assert prompts2.played_prompts == [VoicePrompt.WHATSAPP_NOT_LINKED]
        assert orch2.state == CallState.IDLE

        # 3. No Wi-Fi / internet
        orch3, ata3, _, prompts3, _, _ = _make_harness(tmp_path, wifi_connected=False)
        await ata3.simulate_dial("1")
        assert prompts3.played_prompts == [VoicePrompt.NO_INTERNET]
        assert orch3.state == CallState.IDLE

        # 4. Invalid short dial
        await ata.simulate_dial("9")
        assert prompts.played_prompts[-1] == VoicePrompt.INVALID_NUMBER

    asyncio.run(_run())


def test_service_codes_and_dtmf(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, _, prompts, _, wifi_setup_calls = _make_harness(tmp_path)

        # *0# speaks status & IP
        await ata.simulate_dial("*0#")
        assert len(prompts.spoken_statuses) == 1
        status = prompts.spoken_statuses[0]
        assert status.wifi_connected is True
        assert status.ip_address == "192.168.1.42"
        assert status.whatsapp_linked is True
        assert status.handset_connected is True
        assert orch.state == CallState.IDLE

        # **999# triggers Wi-Fi setup hotspot and plays prompt
        await ata.simulate_dial("**999#")
        assert wifi_setup_calls == [True]
        assert prompts.played_prompts == [VoicePrompt.WIFI_SETUP_STARTED]
        assert orch.state == CallState.IDLE

        # In-band/RFC4733 DTMF handled cleanly without error
        await ata.simulate_dtmf("5")
        assert orch.state == CallState.IDLE

    asyncio.run(_run())


def test_slow_outgoing_dial_plays_connecting_prompt_and_cancels_cleanly(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, wa, prompts, _, _ = _make_harness(tmp_path)
        orch._connecting_prompt_delay_sec = 0.02

        # 1. Fast dial (< delay) does NOT play "Connecting."
        wa.dial_delay_sec = 0.0
        await ata.simulate_dial("1")
        assert prompts.played_prompts == []
        assert orch.state == CallState.OUTGOING_RINGING
        await ata.simulate_hangup()

        # 2. Slow dial (> delay) plays "Connecting." while waiting
        wa.dial_delay_sec = 0.06
        await ata.simulate_dial("1")
        assert prompts.played_prompts == [VoicePrompt.CONNECTING]
        assert orch.state == CallState.OUTGOING_RINGING
        await ata.simulate_hangup()

        # 3. Slow dial to number not on WhatsApp plays Connecting then Number Not On WhatsApp
        prompts.played_prompts.clear()
        await ata.simulate_dial("2")
        assert prompts.played_prompts == [
            VoicePrompt.CONNECTING,
            VoicePrompt.NUMBER_NOT_ON_WHATSAPP,
        ]
        assert orch.state == CallState.IDLE

        # 4. Hangup while slow dial + Connecting prompt are in progress cancels playback
        prompts.played_prompts.clear()
        prompt_started = asyncio.Event()
        prompt_hold = asyncio.Event()

        async def _blocking_prompt(p: VoicePrompt) -> None:
            prompts.played_prompts.append(p)
            prompt_started.set()
            await prompt_hold.wait()

        prompts.play_prompt = _blocking_prompt  # type: ignore[method-assign]
        wa.dial_delay_sec = 0.25
        dial_task = asyncio.create_task(ata.simulate_dial("1"))
        await prompt_started.wait()
        await ata.simulate_hangup()
        prompt_hold.set()
        await dial_task
        assert prompts.played_prompts == [VoicePrompt.CONNECTING]
        assert getattr(prompts, "cancel_count", 0) >= 1
        assert orch.state == CallState.IDLE

    asyncio.run(_run())


def test_incoming_video_call_plays_answering_video_call_prompt(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, ata, wa, prompts, _, _ = _make_harness(tmp_path)
        orch._video_answer_prompt_delay_sec = 0.01

        # 1. Voice call answering quickly plays no prompt
        wa.answer_delay_sec = 0.0
        await wa.simulate_incoming_call(caller_name="Mom", caller_number="+353871112222")
        assert orch.snapshot().is_video is False
        await ata.simulate_answer()
        await asyncio.sleep(0.03)
        assert prompts.played_prompts == []
        assert orch.state == CallState.IN_CALL
        await ata.simulate_hangup()

        # 2. Incoming video call plays "Answering video call." in parallel with answer
        wa.answer_delay_sec = 0.04
        await wa.simulate_incoming_call(
            caller_name="Mom", caller_number="+353871112222", is_video=True
        )
        assert orch.snapshot().is_video is True
        await ata.simulate_answer()
        await asyncio.sleep(0.03)
        assert prompts.played_prompts == [VoicePrompt.ANSWERING_VIDEO_CALL]
        assert orch.state == CallState.IN_CALL
        assert wa.answered_count == 2
        await ata.simulate_hangup()
        assert orch.snapshot().is_video is False

        # 3. Late video-flag upgrade while still ringing still triggers video prompt
        prompts.played_prompts.clear()
        await wa.simulate_incoming_call(
            caller_name="Mom", caller_number="+353871112222", is_video=False
        )
        assert orch.snapshot().is_video is False
        await wa.simulate_incoming_call(
            caller_name="Mom", caller_number="+353871112222", is_video=True
        )
        assert orch.snapshot().is_video is True
        await ata.simulate_answer()
        await asyncio.sleep(0.03)
        assert prompts.played_prompts == [VoicePrompt.ANSWERING_VIDEO_CALL]
        await ata.simulate_hangup()

    asyncio.run(_run())

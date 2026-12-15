"""End-to-end tests for the Call Orchestrator FSM with real HFP AT framing."""

from __future__ import annotations

import asyncio
from pathlib import Path

from whatsapp_phone.audio import MockPromptPlayer, VoicePrompt
from whatsapp_phone.config import AppConfig
from whatsapp_phone.hfp.mock_hfp import MockHFPBackend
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
    MockHFPBackend,
    MockWhatsAppController,
    MockPromptPlayer,
    SpeedDialStore,
    list[bool],
]:
    config = AppConfig()
    speed_dial = SpeedDialStore(tmp_path)
    speed_dial.upsert("1", "Niklas", "087 111 2222", default_country_code="+353")
    speed_dial.upsert("2", "NotOnWA", "087 999 0000", default_country_code="+353")

    hfp = MockHFPBackend(connected=True, auto_slc=True)
    wa = MockWhatsAppController(linked=wa_linked)
    wa.invalid_numbers.add("+353879990000")
    prompts = MockPromptPlayer()
    wifi_setup_calls: list[bool] = []

    async def _trigger_wifi_setup() -> None:
        wifi_setup_calls.append(True)

    orchestrator = CallOrchestrator(
        config=config,
        speed_dial=speed_dial,
        hfp=hfp,
        whatsapp=wa,
        prompts=prompts,
        network_provider=lambda: NetworkSnapshot(
            wifi_connected=wifi_connected,
            ip_address="192.168.1.42" if wifi_connected else None,
            ssid="HomeWiFi" if wifi_connected else None,
        ),
        on_wifi_setup_requested=_trigger_wifi_setup,
    )
    return orchestrator, hfp, wa, prompts, speed_dial, wifi_setup_calls


def test_outgoing_speed_dial_call_and_redial_lifecycle(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, hfp, wa, _prompts, _, _ = _make_harness(tmp_path)
        assert orch.state == CallState.IDLE
        assert orch.is_busy_for_update is False

        # Dial speed dial 1 via raw Cell2Jack AT command
        await hfp.inject_at("ATD1;\r")
        assert wa.placed_calls == ["+353871112222"]
        assert orch.state == CallState.OUTGOING_RINGING
        assert orch.is_busy_for_update is True
        assert hfp.sco_active is True
        assert "+CIEV: 3,2" in hfp.tx_text()
        assert "+CIEV: 3,3" in hfp.tx_text()

        # Remote answers
        await wa.simulate_remote_answer()
        assert orch.state == CallState.IN_CALL
        assert "+CIEV: 2,1" in hfp.tx_text()
        assert "+CIEV: 3,0" in hfp.tx_text()

        # User hangs up handset
        await hfp.inject_at("AT+CHUP\r")
        assert orch.state == CallState.IDLE
        assert orch.is_busy_for_update is False
        assert wa.ended_count == 1
        assert hfp.sco_active is False
        assert "+CIEV: 2,0" in hfp.tx_text()

        # Redial via Cell2Jack AT+BLDN
        await hfp.inject_at("AT+BLDN\r")
        assert wa.placed_calls == ["+353871112222", "+353871112222"]
        assert orch.state == CallState.OUTGOING_RINGING

        # Remote hangs up while ringing
        await wa.simulate_remote_hangup()
        assert orch.state == CallState.IDLE
        assert hfp.sco_active is False

    asyncio.run(_run())


def test_incoming_call_ring_clip_answer_and_decline(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, hfp, wa, _, _, _ = _make_harness(tmp_path)

        # Incoming call with phone number matching speed dial -> enriches name to "Niklas"
        await wa.simulate_incoming_call(caller_name="+353871112222", caller_number="+353871112222")
        assert orch.state == CallState.INCOMING_RINGING
        assert orch.is_busy_for_update is True
        assert hfp.ringing is True
        tx = hfp.tx_text()
        assert "+CIEV: 3,1" in tx
        assert "RING" in tx
        assert '+CLIP: "+353871112222",145,,,"Niklas"' in tx

        # Handset off-hook (ATA) answers call
        await hfp.inject_at("ATA\r")
        assert orch.state == CallState.IN_CALL
        assert wa.answered_count == 1
        assert hfp.ringing is False
        assert hfp.sco_active is True

        # Remote ends call
        await wa.simulate_remote_hangup()
        assert orch.state == CallState.IDLE
        assert hfp.sco_active is False

        # Second incoming call declined by handset (AT+CHUP)
        await wa.simulate_incoming_call(caller_name="Spam Caller", caller_number="+447911123456")
        assert orch.state == CallState.INCOMING_RINGING
        await hfp.inject_at("AT+CHUP\r")
        assert orch.state == CallState.IDLE
        assert wa.declined_count == 1
        assert hfp.ringing is False

    asyncio.run(_run())


def test_hangup_during_in_flight_dial_prevents_ghost_call(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, hfp, wa, _, _, _ = _make_harness(tmp_path)
        wa.dial_delay_sec = 0.05

        dial_task = asyncio.create_task(hfp.inject_at("ATD1;\r"))
        await asyncio.sleep(0.01)
        assert orch.state == CallState.OUTGOING_DIALING

        # User hangs up before WhatsApp finishes dialing
        await hfp.inject_at("AT+CHUP\r")
        await dial_task

        assert orch.state == CallState.IDLE
        assert hfp.sco_active is False
        assert wa.ended_count >= 1

    asyncio.run(_run())


def test_observer_connected_before_dial_returns_does_not_abort_call(tmp_path: Path) -> None:
    """Regression: MutationObserver firing active during place_voice_call must NOT hang up."""

    async def _run() -> None:
        orch, hfp, wa, _, _, _ = _make_harness(tmp_path)
        wa.dial_delay_sec = 0.05

        dial_task = asyncio.create_task(hfp.inject_at("ATD1;\r"))
        await asyncio.sleep(0.01)
        assert orch.state == CallState.OUTGOING_DIALING

        # Observer fires call-active before place_voice_call returns RINGING
        await wa.simulate_remote_answer()
        await dial_task

        assert orch.state == CallState.IN_CALL
        assert wa.ended_count == 0
        assert hfp.sco_active is True

    asyncio.run(_run())


def test_offline_prompts_for_unlinked_offline_and_not_on_whatsapp(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1. Number not on WhatsApp
        orch, hfp, _, prompts, _, _ = _make_harness(tmp_path)
        await hfp.inject_at("ATD2;\r")
        assert prompts.played_prompts == [VoicePrompt.NUMBER_NOT_ON_WHATSAPP]
        assert orch.state == CallState.IDLE
        assert hfp.sco_active is False

        # 2. WhatsApp not linked
        orch2, hfp2, wa2, prompts2, _, _ = _make_harness(tmp_path, wa_linked=False)
        assert wa2.status().link_state == WhatsAppLinkState.NEEDS_LINK
        await hfp2.inject_at("ATD1;\r")
        assert prompts2.played_prompts == [VoicePrompt.WHATSAPP_NOT_LINKED]
        assert orch2.state == CallState.IDLE

        # 3. No Wi-Fi / internet
        orch3, hfp3, _, prompts3, _, _ = _make_harness(tmp_path, wifi_connected=False)
        await hfp3.inject_at("ATD1;\r")
        assert prompts3.played_prompts == [VoicePrompt.NO_INTERNET]
        assert orch3.state == CallState.IDLE

        # 4. Invalid short dial
        await hfp.inject_at("ATD9;\r")
        assert prompts.played_prompts[-1] == VoicePrompt.INVALID_NUMBER

    asyncio.run(_run())


def test_service_codes_and_handset_volume_sync(tmp_path: Path) -> None:
    async def _run() -> None:
        orch, hfp, _, prompts, _, wifi_setup_calls = _make_harness(tmp_path)

        # *0# speaks status & IP
        await hfp.inject_at("ATD*0#;\r")
        assert len(prompts.spoken_statuses) == 1
        status = prompts.spoken_statuses[0]
        assert status.wifi_connected is True
        assert status.ip_address == "192.168.1.42"
        assert status.whatsapp_linked is True
        assert orch.state == CallState.IDLE

        # **999# triggers Wi-Fi setup hotspot and plays prompt
        await hfp.inject_at("ATD**999#;\r")
        assert wifi_setup_calls == [True]
        assert prompts.played_prompts == [VoicePrompt.WIFI_SETUP_STARTED]
        assert orch.state == CallState.IDLE

        # Handset speaker & mic gain updates propagate to audio controller
        await hfp.inject_at("AT+VGS=15\rAT+VGM=9\r")
        assert prompts.speaker_volume == 1.0
        assert prompts.mic_gain == 0.6

    asyncio.run(_run())

"""Tests for power-loss-safe config persistence and selectors.json validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from whatsapp_phone import get_version
from whatsapp_phone.config import DEFAULT_GITHUB_REPO, AppConfig, ConfigStore
from whatsapp_phone.whatsapp.selectors import load_selectors


def test_default_config_targets_ireland_and_ht801_defaults(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    cfg = store.load()
    assert cfg.default_country_code == "+353"
    assert cfg.timezone == "Europe/Dublin"
    assert cfg.updater.github_repo == DEFAULT_GITHUB_REPO == "Niklasmelton/whatsapp-phone"
    assert cfg.audio.rtp_codec == "auto"
    assert cfg.ata.ethernet_interface == "eth0"
    assert cfg.ata.server_ip == "10.77.0.1"
    assert cfg.ata.sip_port == 5060
    assert cfg.ata.sip_user == "1001"
    assert cfg.ata.dial_plan == "auto"
    assert cfg.ata.no_key_timeout_sec == 4
    assert cfg.ata.smart_us_uk_ie_dialing is True
    assert cfg.wifi.ap_ssid == "WhatsAppPhone-Setup"
    assert cfg.wifi.ap_ip == "192.168.4.1"


def test_atomic_config_roundtrip_and_bounds(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    cfg = AppConfig(default_country_code="44")
    cfg.audio.speaker_volume = 1.2
    cfg.audio.mic_gain = 0.7
    cfg.audio.rtp_codec = "pcmu"
    cfg.ata.sip_user = "2001"
    cfg.ata.sip_port = 5070
    cfg.ata.no_key_timeout_sec = 3
    store.save(cfg)

    assert store.path.is_file()
    # Ensure no lingering temp files
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]

    reloaded = store.load()
    assert reloaded.default_country_code == "+44"
    assert reloaded.audio.speaker_volume == pytest.approx(1.2)
    assert reloaded.audio.mic_gain == pytest.approx(0.7)
    assert reloaded.audio.rtp_codec == "pcmu"
    assert reloaded.ata.sip_user == "2001"
    assert reloaded.ata.sip_port == 5070
    assert reloaded.ata.no_key_timeout_sec == 3

    # Legacy wildcard dial plan migrates automatically to smart "auto"
    migrated = AppConfig.from_dict(
        {"ata": {"dial_plan": "{ x+ | *x+ | **x+ | *xx*x+ }", "no_key_timeout_sec": 0}}
    )
    assert migrated.ata.dial_plan == "auto"
    assert migrated.ata.no_key_timeout_sec == 1


def test_corrupted_config_falls_back_safely(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    store.path.write_text("{corrupted-json", encoding="utf-8")
    cfg = store.load()
    assert cfg.default_country_code == "+353"


def test_selectors_json_loads_and_formats_send_url() -> None:
    bundle = load_selectors()
    assert bundle.schema_version >= 1
    assert bundle.send_url("+353 87 123 4567") == "https://web.whatsapp.com/send?phone=353871234567"
    assert bundle.chat_and_dial["voice_call_button"]
    assert bundle.linking_phone_number["pairing_code_container"]
    assert bundle.call_controls["incoming_call_banner"]
    assert "[data-testid='voip-accept-call-button']" in (
        bundle.call_controls["incoming_call_banner"]
    )
    assert "button[aria-label='Accept']" in bundle.call_controls["incoming_call_banner"]
    assert "[role='toolbar'][aria-label='Call controls'] button[aria-label='Join']" in (
        bundle.call_controls["incoming_call_banner"]
    )
    assert "[data-testid='voip-container-incoming-video-call']" in (
        bundle.call_controls["incoming_call_banner"]
    )
    assert "[data-testid='voip-accept-call-button']" in bundle.call_controls["accept_call_button"]
    assert "[role='toolbar'][aria-label='Call controls'] button[aria-label='Join']" in (
        bundle.call_controls["accept_call_button"]
    )
    assert "[data-testid='voip-reject-call-button']" in bundle.call_controls["decline_call_button"]
    assert "[role='toolbar'][aria-label='Call controls'] button[aria-label='Ignore']" in (
        bundle.call_controls["decline_call_button"]
    )
    assert "[data-testid='voip-end-call-button']" in bundle.call_controls["end_call_button"]
    assert bundle.call_controls["camera_off_button"]
    assert bundle.call_controls["incoming_video_call_markers"]
    assert "[data-testid='voip-container-video-call']" in (
        bundle.call_controls["active_call_markers"]
    )
    assert "[data-testid='voip-container-connected-lonely']" in (
        bundle.call_controls["active_call_markers"]
    )
    assert "[data-testid='voip-end-call-button']" in bundle.call_controls["active_call_markers"]


def test_bundled_voice_prompts_have_valid_audio_frames() -> None:
    import wave

    from whatsapp_phone.audio import VoicePrompt

    prompts_dir = Path(__file__).resolve().parents[1] / "assets" / "prompts"
    for prompt in VoicePrompt:
        wav_path = prompts_dir / f"{prompt.value}.wav"
        assert wav_path.is_file(), f"Missing bundled prompt WAV: {wav_path.name}"
        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 16000
            assert wf.getnframes() > 0, f"Prompt WAV has zero audio frames: {wav_path.name}"


def test_version_file_readable() -> None:
    expected = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
    assert expected
    assert get_version() == expected


def test_resolve_release_root_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whatsapp_phone.paths import resolve_release_root

    (tmp_path / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    (tmp_path / "selectors.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("WHATSAPP_PHONE_RELEASE_DIR", str(tmp_path))
    assert resolve_release_root("/nonexistent/site-packages/pkg.py") == tmp_path
    assert get_version() == "9.9.9"

"""Tests for infra.json manifest, selector overrides, and Advanced Web UI services."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from whatsapp_phone.ata.mock_ata import MockATABackend
from whatsapp_phone.audio import MockPromptPlayer
from whatsapp_phone.config import ConfigStore
from whatsapp_phone.speed_dial import SpeedDialStore
from whatsapp_phone.state_machine import CallOrchestrator
from whatsapp_phone.updater.atomic_updater import AtomicUpdater, atomic_symlink_swap
from whatsapp_phone.updater.infra_manager import (
    InfraApplyResult,
    InfraManifest,
    apply_infra_manifest,
    sync_ap_dhcp_config,
    sync_ata_dhcp_config,
    sync_pipewire_configs,
    write_chromium_flags_env,
)
from whatsapp_phone.web.app import AppServices
from whatsapp_phone.whatsapp.mock_whatsapp import MockWhatsAppController
from whatsapp_phone.whatsapp.selectors import (
    OVERRIDE_FILENAME,
    load_selectors,
)
from whatsapp_phone.wifi.mock_wifi import MockWiFiManager


def test_infra_manifest_loads_and_writes_chromium_flags(tmp_path: Path) -> None:
    manifest = InfraManifest.load(Path(__file__).resolve().parents[1] / "infra.json")
    assert manifest.schema_version >= 1
    assert "chromium" in manifest.apt_ensure
    assert "chromium" in manifest.apt_upgrade
    assert "bluez" not in manifest.apt_ensure

    env_file = tmp_path / "chromium-extra-flags.env"
    changed1 = write_chromium_flags_env(("--disable-features=Foo", "--lang=en-IE"), env_file)
    assert changed1 is True
    assert "CHROMIUM_EXTRA_FLAGS=" in env_file.read_text(encoding="utf-8")
    # Writing identical flags again reports no change
    assert write_chromium_flags_env(("--disable-features=Foo", "--lang=en-IE"), env_file) is False

    # apply_infra_manifest in non-apt test mode still succeeds cleanly
    rel_dir = tmp_path / "rel"
    rel_dir.mkdir()
    (rel_dir / "infra.json").write_text(
        '{"schema_version": 1, "chromium_extra_flags": ["--enable-logging"]}\n',
        encoding="utf-8",
    )
    res = asyncio.run(
        apply_infra_manifest(rel_dir, allow_apt_upgrades=False, chromium_env_path=env_file)
    )
    assert res.ok is True
    assert res.browser_restart_needed is True


def test_updater_runs_infra_upgrade_when_app_up_to_date_and_idle(tmp_path: Path) -> None:
    async def _run() -> None:
        install_root = tmp_path / "opt"
        state_dir = tmp_path / "state"
        rel = install_root / "releases" / "0.1.0"
        rel.mkdir(parents=True)
        (rel / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        atomic_symlink_swap(install_root / "current", rel)

        class _NoNewRelease:
            async def fetch_latest_release(self) -> None:
                return None

            async def fetch_text(self, _u: str) -> str:
                return ""

            async def download_file(self, _u: str, dest: Path) -> Path:
                return dest

        infra_calls: list[tuple[Path, bool]] = []

        async def _fake_infra(path: Path, allow_apt: bool) -> InfraApplyResult:
            infra_calls.append((path, allow_apt))
            return InfraApplyResult(ok=True, message="Chromium checked.")

        async def _idle_health() -> dict[str, Any]:
            return {"ok": True, "version": "0.1.0", "call_state": "idle", "busy_for_update": False}

        # By default (auto_upgrade_chromium=False), up_to_date skips rolling apt upgrades
        updater_default = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=_NoNewRelease(),
            health_checker=_idle_health,
            infra_applier=_fake_infra,
        )
        outcome_default = await updater_default.check_and_apply()
        assert outcome_default.status == "up_to_date"
        assert infra_calls == []

        # When auto_upgrade_chromium is explicitly enabled, up_to_date runs infra_applier
        cfg_store = ConfigStore(state_dir)
        cfg = cfg_store.load()
        cfg.updater.auto_upgrade_chromium = True
        cfg_store.save(cfg)
        updater = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=_NoNewRelease(),
            health_checker=_idle_health,
            infra_applier=_fake_infra,
        )
        outcome = await updater.check_and_apply()
        assert outcome.status == "up_to_date"
        assert len(infra_calls) == 1
        assert infra_calls[0][1] is True

    asyncio.run(_run())


def test_advanced_config_and_hot_selector_override(tmp_path: Path) -> None:
    cfg_store = ConfigStore(tmp_path)
    cfg = cfg_store.load()
    sd = SpeedDialStore(tmp_path)
    ata = MockATABackend()
    wa = MockWhatsAppController()
    prompts = MockPromptPlayer()
    wifi = MockWiFiManager()
    orch = CallOrchestrator(
        config=cfg, speed_dial=sd, ata=ata, whatsapp=wa, prompts=prompts
    )
    services = AppServices(
        config_store=cfg_store,
        speed_dial=sd,
        orchestrator=orch,
        ata=ata,
        whatsapp=wa,
        prompts=prompts,
        wifi=wifi,
        state_dir=tmp_path,
    )

    # Advanced settings update
    updated = services.update_advanced_config(
        {
            "rtp_codec": "pcmu",
            "ata_server_ip": "10.77.0.1",
            "sip_port": 5062,
            "sip_user": "1002",
            "no_key_timeout_sec": 3,
            "smart_us_uk_ie_dialing": False,
            "options_interval_sec": 20.0,
            "auto_upgrade_chromium": False,
            "github_repo": "Niklasmelton/whatsapp-phone",
        }
    )
    assert updated.audio.rtp_codec == "pcmu"
    assert updated.ata.sip_port == 5062
    assert updated.ata.sip_user == "1002"
    assert updated.ata.no_key_timeout_sec == 3
    assert updated.ata.smart_us_uk_ie_dialing is False
    assert updated.ata.options_interval_sec == 20.0
    assert updated.updater.auto_upgrade_chromium is False

    with pytest.raises(ValueError, match="rtp_codec"):
        services.update_advanced_config({"rtp_codec": "invalid"})

    # Hot-reload selectors override
    base = services.get_active_selectors().to_dict()
    base["chat_and_dial"]["voice_call_button"] = ["button[data-custom='call']"]
    bundle = services.apply_selectors_override(base)
    assert bundle.source == "override"
    assert wa.selectors.source == "override"
    assert wa.selectors.chat_and_dial["voice_call_button"] == ("button[data-custom='call']",)
    assert (tmp_path / OVERRIDE_FILENAME).is_file()

    # Corrupted override falls back cleanly to bundled
    (tmp_path / OVERRIDE_FILENAME).write_text("{broken", encoding="utf-8")
    fallback = load_selectors(state_dir=tmp_path)
    assert fallback.source == "bundled"

    # Reset override restores bundled defaults
    restored = services.reset_selectors_override()
    assert restored.source == "bundled"
    assert wa.selectors.source == "bundled"
    assert not (tmp_path / OVERRIDE_FILENAME).exists()


def test_sync_pipewire_and_ata_dhcp_configs(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    audio_dest = tmp_path / "pipewire.conf.d" / "51-whatsapp-phone-audio.conf"
    pulse_dest = tmp_path / "pipewire-pulse.conf.d" / "51-whatsapp-phone-pulse.conf"
    wp_dest = tmp_path / "wireplumber.conf.d" / "51-whatsapp-phone-audio.conf"
    dhcp_dest = tmp_path / "whatsapp-phone" / "dnsmasq-ata.conf"

    assert (
        sync_pipewire_configs(
            repo_root,
            audio_dest=audio_dest,
            pulse_dest=pulse_dest,
            wireplumber_dest=wp_dest,
        )
        is True
    )
    assert "default.clock.quantum" in audio_dest.read_text(encoding="utf-8")
    assert "pulse.default.tlength" in pulse_dest.read_text(encoding="utf-8")
    assert "monitor.alsa = disabled" in wp_dest.read_text(encoding="utf-8")
    assert (
        sync_pipewire_configs(
            repo_root,
            audio_dest=audio_dest,
            pulse_dest=pulse_dest,
            wireplumber_dest=wp_dest,
        )
        is False
    )

    assert sync_ata_dhcp_config(repo_root, dhcp_dest=dhcp_dest) is True
    assert "dhcp-option=66" in dhcp_dest.read_text(encoding="utf-8")
    assert sync_ata_dhcp_config(repo_root, dhcp_dest=dhcp_dest) is False


def test_generate_prompts_is_incremental_and_supports_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    import json

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "generate_prompts.py"
    spec = importlib.util.spec_from_file_location("generate_prompts", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    calls: list[Path] = []

    def _fake_synth(text: str, out_path: Path) -> None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(f"RIFF:{text}".encode())
        calls.append(out_path)

    monkeypatch.setattr(mod, "synthesize_wav", _fake_synth)

    total = len(mod.PROMPTS) + len(mod.DIGITS)

    # First run generates all WAV prompts
    gen1, skip1 = mod.generate_all_prompts(tmp_path)
    assert (gen1, skip1) == (total, 0)
    assert (tmp_path / mod.MANIFEST_FILENAME).is_file()

    # Second run skips everything
    calls.clear()
    gen2, skip2 = mod.generate_all_prompts(tmp_path)
    assert (gen2, skip2) == (0, total)
    assert calls == []

    # Deleting a single WAV regenerates only that file
    (tmp_path / "ready.wav").unlink()
    gen3, skip3 = mod.generate_all_prompts(tmp_path)
    assert (gen3, skip3) == (1, total - 1)
    assert calls == [tmp_path / "ready.wav"]

    # Changing a prompt entry in the manifest regenerates only that clip
    calls.clear()
    manifest_path = tmp_path / mod.MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["digits/0.wav"] = "old text"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    gen4, skip4 = mod.generate_all_prompts(tmp_path)
    assert (gen4, skip4) == (1, total - 1)
    assert calls == [tmp_path / "digits" / "0.wav"]

    # Force regenerates everything
    calls.clear()
    gen5, skip5 = mod.generate_all_prompts(tmp_path, force=True)
    assert (gen5, skip5) == (total, 0)
    assert len(calls) == total


def test_sync_ap_dhcp_config_copies_when_changed(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dest = tmp_path / "dnsmasq-ap.conf"
    assert sync_ap_dhcp_config(repo_root, dest) is True
    assert dest.is_file()
    content = dest.read_text(encoding="utf-8")
    assert "dhcp-authoritative" in content
    assert "address=/mask.icloud.com/" in content
    assert sync_ap_dhcp_config(repo_root, dest) is False

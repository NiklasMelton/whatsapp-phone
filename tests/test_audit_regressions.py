"""Regression tests covering critical findings from the independent committee audit."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from whatsapp_phone.ata.mock_ata import MockATABackend
from whatsapp_phone.ata.sip_gateway import GrandstreamSIPGateway
from whatsapp_phone.ata.sip_message import SipRequest, SipResponse, parse_sip_message
from whatsapp_phone.audio import MockPromptPlayer, VoicePrompt
from whatsapp_phone.config import (
    AppConfig,
    ATAConfig,
    AudioConfig,
    ConfigStore,
    atomic_write_json,
)
from whatsapp_phone.speed_dial import (
    DialKind,
    SpeedDialStore,
    normalize_phone_number,
    resolve_dial_input,
)
from whatsapp_phone.state_machine import CallOrchestrator, CallState, NetworkSnapshot
from whatsapp_phone.updater.atomic_updater import AtomicUpdater, atomic_symlink_swap
from whatsapp_phone.updater.infra_manager import sync_chromium_policy, sync_systemd_units
from whatsapp_phone.updater.release_client import ReleaseInfo, compute_sha256
from whatsapp_phone.web.app import (
    AppServices,
    _is_ap_restricted_path,
    _is_ata_or_local_client,
    create_app,
)
from whatsapp_phone.whatsapp.controller import PlaywrightWhatsAppController
from whatsapp_phone.whatsapp.interface import WhatsAppLinkState
from whatsapp_phone.whatsapp.mock_whatsapp import MockWhatsAppController
from whatsapp_phone.whatsapp.selectors import load_selectors, save_selectors_override
from whatsapp_phone.wifi.control_ipc import ControlSocketServer, send_control_request
from whatsapp_phone.wifi.mock_wifi import MockWiFiManager


def test_control_socket_ipc_roundtrip_busy_and_unknown_action() -> None:
    import tempfile

    async def _run() -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="wp-ipc-") as short_dir:
            sock_path = Path(short_dir) / "c.sock"
            gate = asyncio.Event()
            started = asyncio.Event()

            async def _handler(req: dict[str, Any]) -> dict[str, Any]:
                action = req["action"]
                if action == "status":
                    return {"ok": True, "connected": True}
                if action == "connect":
                    started.set()
                    await gate.wait()
                    return {"ok": True, "success": True, "ssid": req.get("ssid")}
                return {"ok": True, "action": action}

            server = ControlSocketServer(sock_path, _handler)
            await server.start()
            try:
                # Read-only status succeeds
                st = await send_control_request(sock_path, {"action": "status"})
                assert st["ok"] is True and st["connected"] is True

                # Unsupported action rejected
                bad = await send_control_request(sock_path, {"action": "rm_rf"})
                assert bad["ok"] is False

                # Concurrent mutating operation returns immediate busy instead of overwriting
                t1 = asyncio.create_task(
                    send_control_request(sock_path, {"action": "connect", "ssid": "HomeWiFi"})
                )
                await started.wait()
                busy = await send_control_request(sock_path, {"action": "start_ap"})
                assert busy["ok"] is False
                assert busy.get("busy") is True

                gate.set()
                res1 = await t1
                assert res1["ok"] is True
                assert res1["ssid"] == "HomeWiFi"
            finally:
                await server.stop()

    asyncio.run(_run())


def test_atomic_write_json_mode_readable_and_malformed_config_types(tmp_path: Path) -> None:
    out = tmp_path / "updater_state.json"
    atomic_write_json(out, {"status": "ok"}, mode=0o644)
    mode = stat.S_IMODE(os.stat(out).st_mode)
    assert mode == 0o644

    store = ConfigStore(tmp_path)
    store.path.write_text(
        json.dumps({"audio": "not-a-dict", "ata": {"sip_port": "invalid"}, "web_port": "bad"}),
        encoding="utf-8",
    )
    cfg = store.load()
    assert cfg.ata.sip_port == 5060
    assert cfg.web_port == 80


def test_security_github_repo_pinned_csrf_provisioning_and_xss_fix(tmp_path: Path) -> None:
    try:
        from fastapi.testclient import TestClient  # type: ignore[import-not-found]
    except ImportError:
        return

    cfg_store = ConfigStore(tmp_path)
    cfg = cfg_store.load()
    sd = SpeedDialStore(tmp_path)
    ata = MockATABackend(connected=True)
    wa = MockWhatsAppController(linked=True)
    prompts = MockPromptPlayer()
    wifi = MockWiFiManager(connected=True)
    orch = CallOrchestrator(config=cfg, speed_dial=sd, ata=ata, whatsapp=wa, prompts=prompts)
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
    services.update_advanced_config({"sip_password": "secret-ata-password"})
    app = create_app(services)
    client = TestClient(app)

    # 1. github_repo cannot be hijacked via Web UI
    hijack = client.post("/api/advanced/config", json={"github_repo": "evil/backdoor"})
    assert hijack.status_code == 400

    # 2. Cross-site Origin / Sec-Fetch-Site rejected on mutating routes
    csrf1 = client.post(
        "/api/advanced/reboot",
        headers={"origin": "https://evil.example"},
    )
    assert csrf1.status_code == 403
    csrf2 = client.post(
        "/api/advanced/reboot",
        headers={"sec-fetch-site": "cross-site"},
    )
    assert csrf2.status_code == 403

    # 3. sip_password is never exposed in plaintext in status or config endpoints
    assert client.get("/api/status").json()["settings"]["sip_password"] == ""
    assert client.get("/api/status").json()["settings"]["sip_password_set"] is True
    assert client.get("/api/ata/status").json()["provisioning"]["sip_password"] == ""
    assert client.get("/api/advanced/config").json()["config"]["ata"]["sip_password"] == ""

    # 4. Provisioning subnet guard blocks LAN Wi-Fi clients and allows ATA subnet / localhost
    assert _is_ata_or_local_client("10.77.0.10", "10.77.0.1") is True
    assert _is_ata_or_local_client("127.0.0.1", "10.77.0.1") is True
    assert _is_ata_or_local_client("192.168.1.50", "10.77.0.1") is False

    # 5. AP-mode restricted route matcher blocks non-Wi-Fi APIs
    assert _is_ap_restricted_path("/api/advanced/reboot") is True
    assert _is_ap_restricted_path("/api/whatsapp/pair-code") is True
    assert _is_ap_restricted_path("/api/wifi/connect") is False
    assert _is_ap_restricted_path("/api/wifi/scan") is False

    # 6. Already-linked WhatsApp rejects pair-code requests with 409
    pair = client.post("/api/whatsapp/pair-code", json={"phone": "+353871234567"})
    assert pair.status_code == 409

    # 7. Speed Dial UI does not inject contact names into innerHTML
    app_js = (
        Path(__file__).resolve().parents[1] / "src" / "whatsapp_phone" / "web" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    assert "div.innerHTML" not in app_js


def test_emergency_numbers_and_smart_dialing_country_guard(tmp_path: Path) -> None:
    store = SpeedDialStore(tmp_path)
    for num in ("911", "112", "999"):
        with pytest.raises(ValueError, match="Emergency"):
            store.upsert(num, "Bad", "+353871234567")
        res = resolve_dial_input(num, store, default_country_code="+353", smart_us_uk_ie=True)
        assert res.kind == DialKind.EMERGENCY

    # Non-US/UK/IE default country codes must NOT be hijacked by smart_us_uk_ie=True
    assert (
        normalize_phone_number("9876543210", default_country_code="+91", smart_us_uk_ie=True)
        == "+919876543210"
    )
    assert (
        normalize_phone_number("0612345678", default_country_code="+33", smart_us_uk_ie=True)
        == "+33612345678"
    )

    async def _run() -> None:
        ata = MockATABackend(connected=True)
        wa = MockWhatsAppController(linked=True)
        prompts = MockPromptPlayer()
        orch = CallOrchestrator(
            config=AppConfig(), speed_dial=store, ata=ata, whatsapp=wa, prompts=prompts
        )
        await ata.simulate_dial("911")
        assert prompts.played_prompts == [VoicePrompt.EMERGENCY_NOT_SUPPORTED]
        assert wa.placed_calls == []
        assert orch.state == CallState.IDLE

    asyncio.run(_run())


def test_stale_wifi_cache_refreshed_and_call_teardown_races_fixed(tmp_path: Path) -> None:
    async def _run() -> None:
        sd = SpeedDialStore(tmp_path)
        sd.upsert("1", "Niklas", "+353871112222")
        ata = MockATABackend(connected=True)
        wa = MockWhatsAppController(linked=True)
        prompts = MockPromptPlayer()

        # Stale cached status says disconnected, live refresh says connected!
        async def _live_refresh() -> NetworkSnapshot:
            return NetworkSnapshot(wifi_connected=True, ip_address="192.168.1.99", ssid="HomeWiFi")

        orch = CallOrchestrator(
            config=AppConfig(),
            speed_dial=sd,
            ata=ata,
            whatsapp=wa,
            prompts=prompts,
            network_provider=lambda: NetworkSnapshot(wifi_connected=False),
            network_refresh_provider=_live_refresh,
        )
        await ata.simulate_dial("1")
        assert wa.placed_calls == ["+353871112222"]
        assert orch.state == CallState.OUTGOING_RINGING

        # Browser disconnect mid-call tears down call cleanly
        await wa.set_link_state(WhatsAppLinkState.DISCONNECTED)
        assert orch.state == CallState.IDLE
        assert ata.media_active is False

        # Incoming WhatsApp call while ATA is unregistered does NOT wedge INCOMING_RINGING
        ata._connected = False
        await wa.set_link_state(WhatsAppLinkState.LINKED)
        await wa.simulate_incoming_call("Mom", "+353871112222")
        assert orch.state == CallState.IDLE
        ata._connected = True

        # Superseded prompt must NOT call notify_call_ended on a newer call
        prompt_started = asyncio.Event()
        prompt_release = asyncio.Event()

        async def _slow_prompt(p: VoicePrompt) -> None:
            prompts.played_prompts.append(p)
            prompt_started.set()
            await prompt_release.wait()

        prompts.play_prompt = _slow_prompt  # type: ignore[method-assign]
        t_bad = asyncio.create_task(ata.simulate_dial("9"))
        await prompt_started.wait()
        await ata.simulate_hangup()
        await ata.simulate_dial("1")
        assert orch.state == CallState.OUTGOING_RINGING
        ended_before = ata.signal_log.count("CALL_ENDED")

        prompt_release.set()
        await t_bad
        # Superseded prompt finishing must NOT emit an extra CALL_ENDED killing call "1"
        assert ata.signal_log.count("CALL_ENDED") == ended_before
        assert orch.state == CallState.OUTGOING_RINGING

    asyncio.run(_run())


def test_sip_gateway_rejects_non_ata_subnet_and_acks_late_487() -> None:
    class _Tx:
        def __init__(self) -> None:
            self.sent: list[tuple[bytes, tuple[str, int]]] = []

        def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
            self.sent.append((data, addr))

        def close(self) -> None:
            pass

    async def _run() -> None:
        gw = GrandstreamSIPGateway(ATAConfig(), AudioConfig(), enable_rtp_bridge=False)
        tx = _Tx()
        gw._transport = tx  # type: ignore[assignment]

        # 1. REGISTER from Wi-Fi LAN IP (outside 10.77.0.0/24) is dropped
        lan_reg = SipRequest(
            method="REGISTER",
            uri="sip:10.77.0.1:5060",
            headers=[
                ("Via", "SIP/2.0/UDP 192.168.1.50:5060;branch=z9hG4bKlan1"),
                ("From", "<sip:1001@10.77.0.1>;tag=lan1"),
                ("To", "<sip:1001@10.77.0.1>"),
                ("Call-ID", "lan-reg@192.168.1.50"),
                ("CSeq", "1 REGISTER"),
                ("Contact", "<sip:1001@192.168.1.50:5060>"),
            ],
        )
        await gw._handle_datagram(lan_reg.to_bytes(), ("192.168.1.50", 5060))
        assert tx.sent == []
        assert gw.status().registered is False

        # 2. Register ATA on 10.77.0.10, ring, cancel, then receive late 487 -> ACK reuses Via
        ata_addr = ("10.77.0.10", 5060)
        ata_reg = SipRequest(
            method="REGISTER",
            uri="sip:10.77.0.1:5060",
            headers=[
                ("Via", "SIP/2.0/UDP 10.77.0.10:5060;branch=z9hG4bKata1"),
                ("From", "<sip:1001@10.77.0.1>;tag=ata1"),
                ("To", "<sip:1001@10.77.0.1>"),
                ("Call-ID", "ata-reg@10.77.0.10"),
                ("CSeq", "1 REGISTER"),
                ("Contact", "<sip:1001@10.77.0.10:5060>"),
            ],
        )
        await gw._handle_datagram(ata_reg.to_bytes(), ata_addr)
        tx.sent.clear()

        await gw.notify_incoming_ring("+353871112222", "Niklas")
        inv_msg = parse_sip_message(tx.sent.pop(0)[0])
        assert isinstance(inv_msg, SipRequest) and inv_msg.method == "INVITE"

        await gw.notify_call_ended()
        cancel_msg = parse_sip_message(tx.sent.pop(0)[0])
        assert isinstance(cancel_msg, SipRequest) and cancel_msg.method == "CANCEL"

        resp_487 = SipResponse(
            status_code=487,
            reason="Request Terminated",
            headers=[
                *[("Via", v) for v in inv_msg.via_headers],
                ("From", inv_msg.from_header),
                ("To", f"{inv_msg.to_header};tag=ata-487"),
                ("Call-ID", inv_msg.call_id),
                ("CSeq", "1 INVITE"),
            ],
        )
        await gw._handle_datagram(resp_487.to_bytes(), ata_addr)
        assert tx.sent, "Expected ACK for late 487 Request Terminated"
        ack_msg = parse_sip_message(tx.sent.pop(0)[0])
        assert isinstance(ack_msg, SipRequest) and ack_msg.method == "ACK"
        assert ack_msg.via_headers == inv_msg.via_headers
        await gw.stop()

    asyncio.run(_run())


def test_playwright_first_visible_waits_for_delayed_element() -> None:
    class _DelayedLocator:
        def __init__(self, page: _DelayedPage, sel: str) -> None:
            self._page = page
            self._sel = sel

        @property
        def first(self) -> _DelayedLocator:
            return self

        async def is_visible(self) -> bool:
            self._page.checks += 1
            return self._sel == "[data-link-code]" and self._page.checks >= 3

    class _DelayedPage:
        def __init__(self) -> None:
            self.checks = 0

        def locator(self, sel: str) -> _DelayedLocator:
            return _DelayedLocator(self, sel)

    async def _run() -> None:
        ctrl = PlaywrightWhatsAppController()
        page = _DelayedPage()
        ctrl._page = page
        hit = await ctrl._first_visible(("[data-link-code]",), timeout_ms=500)
        assert hit is not None
        assert page.checks >= 3

    asyncio.run(_run())


def test_updater_disabled_flag_instance_id_crash_loop_and_selector_versioning(
    tmp_path: Path,
) -> None:
    import io
    import tarfile

    async def _run() -> None:
        install_root = tmp_path / "opt"
        state_dir = tmp_path / "state"
        rel = install_root / "releases" / "0.1.0"
        rel.mkdir(parents=True)
        (rel / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        atomic_symlink_swap(install_root / "current", rel)

        tar_path = tmp_path / "whatsapp-phone-0.2.0.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            v_bytes = b"0.2.0\n"
            info = tarfile.TarInfo(name="whatsapp-phone-0.2.0/VERSION")
            info.size = len(v_bytes)
            tf.addfile(info, io.BytesIO(v_bytes))
        sha = compute_sha256(tar_path)

        class _Client:
            async def fetch_latest_release(self) -> ReleaseInfo:
                return ReleaseInfo(
                    version="0.2.0",
                    tag_name="v0.2.0",
                    tarball_name=tar_path.name,
                    tarball_url="https://example/0.2.0",
                    checksums_url="https://example/sums",
                )

            async def fetch_text(self, _u: str) -> str:
                return f"{sha}  {tar_path.name}\n"

            async def download_file(self, _u: str, dest: Path) -> Path:
                dest.write_bytes(tar_path.read_bytes())
                return dest

        # 1. auto_update_enabled=False skips scheduled updates
        cfg_store = ConfigStore(state_dir)
        cfg = cfg_store.load()
        cfg.updater.auto_update_enabled = False
        cfg_store.save(cfg)

        async def _idle_health() -> dict[str, Any]:
            return {
                "ok": True,
                "version": "0.1.0",
                "instance_id": "old-boot-id",
                "call_state": "idle",
                "busy_for_update": False,
                "cdp_connected": True,
            }

        u_disabled = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=_Client(),
            health_checker=_idle_health,
        )
        res_disabled = await u_disabled.check_and_apply()
        assert res_disabled.status == "disabled"

        # 2. Health unreachable + active wp-rtp-bridge -> deferred_busy
        cfg.updater.auto_update_enabled = True
        cfg_store.save(cfg)

        async def _no_health() -> None:
            return None

        async def _rtp_running() -> dict[str, Any]:
            return {
                "active_state": "active",
                "sub_state": "running",
                "n_restarts": 0,
                "rtp_bridge_running": True,
            }

        u_rtp = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=_Client(),
            health_checker=_no_health,
            service_state_checker=_rtp_running,
        )
        assert (await u_rtp.check_and_apply()).status == "deferred_busy"

        # 3. Same instance_id after swap fails _wait_for_healthy (catches un-restarted daemon)
        async def _same_instance_health() -> dict[str, Any]:
            return {
                "ok": True,
                "version": "0.2.0",
                "instance_id": "old-boot-id",
                "call_state": "idle",
                "busy_for_update": False,
                "cdp_connected": True,
            }

        u_inst = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=_Client(),
            health_checker=_same_instance_health,
            health_timeout_sec=0.1,
            health_poll_sec=0.03,
        )
        assert (
            await u_inst._wait_for_healthy("0.2.0", previous_instance_id="old-boot-id")
        ) is False

    asyncio.run(_run())

    # 4. Newer bundled selectors.json supersedes stale override
    bundled_path = tmp_path / "selectors.json"
    base_dict = load_selectors().to_dict()
    base_dict["updated_at"] = "2026-12-24"
    bundled_path.write_text(json.dumps(base_dict), encoding="utf-8")

    override_dict = json.loads(json.dumps(base_dict))
    override_dict["chat_and_dial"]["voice_call_button"] = ["button[data-old='1']"]
    save_selectors_override(tmp_path, override_dict)
    assert load_selectors(bundled_path, state_dir=tmp_path).source == "override"

    # Bump bundled updated_at -> newer bundled wins over stale override
    base_dict["updated_at"] = "2027-01-15"
    bundled_path.write_text(json.dumps(base_dict), encoding="utf-8")
    assert load_selectors(bundled_path, state_dir=tmp_path).source == "bundled"


def test_sync_systemd_units_and_chromium_policy(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    policy_dest = tmp_path / "chromium" / "whatsapp-phone.json"
    assert sync_chromium_policy(repo_root, policy_dest) is True
    policy = json.loads(policy_dest.read_text(encoding="utf-8"))
    assert policy["VideoCaptureAllowed"] is False
    assert policy["AudioCaptureAllowed"] is True
    assert sync_chromium_policy(repo_root, policy_dest) is False

    units_dest = tmp_path / "systemd"
    changed = sync_systemd_units(repo_root, units_dest)
    assert "whatsapp-phone.service" in changed
    assert "whatsapp-phone-wifi-watchdog.service" in changed
    assert sync_systemd_units(repo_root, units_dest) == []

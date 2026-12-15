"""Tests for Web UI AppServices, health API contract, diagnostics ZIP, and FastAPI routes."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path

from whatsapp_phone.audio import MockPromptPlayer
from whatsapp_phone.config import ConfigStore
from whatsapp_phone.hfp.mock_hfp import MockHFPBackend
from whatsapp_phone.speed_dial import SpeedDialStore
from whatsapp_phone.state_machine import CallOrchestrator, NetworkSnapshot
from whatsapp_phone.web.app import AppServices, create_app
from whatsapp_phone.whatsapp.mock_whatsapp import MockWhatsAppController
from whatsapp_phone.wifi.mock_wifi import MockWiFiManager


def _make_services(tmp_path: Path) -> AppServices:
    cfg_store = ConfigStore(tmp_path)
    cfg = cfg_store.load()
    sd = SpeedDialStore(tmp_path)
    sd.upsert("1", "Niklas", "087 123 4567", default_country_code="+353")
    hfp = MockHFPBackend(connected=True, auto_slc=True)
    wa = MockWhatsAppController(linked=False)
    prompts = MockPromptPlayer()
    wifi = MockWiFiManager(connected=True, ssid="EirFiber_5G", ip_address="192.168.1.42")

    orch = CallOrchestrator(
        config=cfg,
        speed_dial=sd,
        hfp=hfp,
        whatsapp=wa,
        prompts=prompts,
        network_provider=lambda: NetworkSnapshot(
            wifi_connected=wifi.cached_status().connected,
            ip_address=wifi.cached_status().ip_address,
            ssid=wifi.cached_status().ssid,
            ap_mode=wifi.cached_status().ap_mode,
        ),
    )
    return AppServices(
        config_store=cfg_store,
        speed_dial=sd,
        orchestrator=orch,
        hfp=hfp,
        whatsapp=wa,
        prompts=prompts,
        wifi=wifi,
        state_dir=tmp_path,
    )


def test_health_status_and_sanitized_diagnostics_zip(tmp_path: Path) -> None:
    # Create a fake secret file under chrome-profile to prove diagnostics never leaks it
    secret_dir = tmp_path / "chrome-profile"
    secret_dir.mkdir(parents=True)
    (secret_dir / "Cookies").write_text("TOP_SECRET_WHATSAPP_SESSION", encoding="utf-8")

    services = _make_services(tmp_path)
    health = services.build_health_payload()
    assert health["ok"] is True
    assert health["call_state"] == "idle"
    assert health["busy_for_update"] is False
    assert health["cdp_connected"] is True
    assert health["handset_connected"] is True

    raw_zip = services.build_diagnostics_zip()
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        names = set(zf.namelist())
        assert {
            "status.json",
            "config_sanitized.json",
            "speed_dial_summary.json",
            "updater_state.json",
            "recent_logs.txt",
        } <= names
        for name in names:
            assert "TOP_SECRET_WHATSAPP_SESSION" not in zf.read(name).decode(
                "utf-8", errors="ignore"
            )
        summary = json.loads(zf.read("speed_dial_summary.json").decode("utf-8"))
        assert summary["count"] == 1
        assert summary["keys"] == ["1"]

    services.trigger_update_apply_request()
    assert (tmp_path / "update_request.json").is_file()


def test_fastapi_routes_when_installed(tmp_path: Path) -> None:
    try:
        from fastapi.testclient import TestClient  # type: ignore[import-not-found]
    except ImportError:
        return  # FastAPI/httpx exercised in CI where `pip install -e .[dev]` runs

    services = _make_services(tmp_path)
    app = create_app(services)
    client = TestClient(app)

    assert client.get("/").status_code == 200
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/hotspot-detect.html", follow_redirects=False).status_code == 302

    # 8-char WhatsApp pairing code
    pair = client.post("/api/whatsapp/pair-code", json={"phone": "087 555 9999"})
    assert pair.status_code == 200
    assert pair.json() == {"phone": "+353875559999", "code": "ABCD-1234"}

    # QR code PNG
    qr = client.get("/api/whatsapp/qr.png")
    assert qr.status_code == 200
    assert qr.headers["content-type"] == "image/png"

    # Speed dial CRUD
    add = client.post(
        "/api/speed-dial", json={"key": "2", "name": "Mary", "phone": "086 111 2222"}
    )
    assert add.status_code == 200
    assert add.json()["entry"]["phone"] == "+353861112222"
    assert client.delete("/api/speed-dial/2").status_code == 200

    # Diagnostics download
    diag = client.get("/api/diagnostics.zip")
    assert diag.status_code == 200
    assert diag.headers["content-type"] == "application/zip"

    # Zero-SSH Bluetooth scan, pair, and forget
    scan = client.post("/api/bluetooth/scan", json={"duration_sec": 2})
    assert scan.status_code == 200
    assert len(scan.json()["devices"]) >= 2
    assert scan.json()["has_paired"] is True

    pair_bt = client.post("/api/bluetooth/pair", json={"address": "AA:BB:CC:DD:EE:FF"})
    assert pair_bt.status_code == 200
    assert services.config_store.load().bluetooth.paired_address == "AA:BB:CC:DD:EE:FF"

    forget_bt = client.delete("/api/bluetooth/AA:BB:CC:DD:EE:FF")
    assert forget_bt.status_code == 200
    assert services.config_store.load().bluetooth.paired_address is None

    # Forget Wi-Fi -> transitions cleanly to WhatsAppPhone-Setup AP
    forget_wifi = client.post("/api/wifi/forget")
    assert forget_wifi.status_code == 200
    assert forget_wifi.json()["wifi"]["ap_mode"] is True
    assert forget_wifi.json()["wifi"]["ssid"] == "WhatsAppPhone-Setup"


def test_mock_hfp_bluetooth_pairing_lifecycle() -> None:
    async def _run() -> None:
        hfp = MockHFPBackend(connected=False, auto_slc=False)
        found = await hfp.scan_bluetooth_devices(duration_sec=2.0)
        assert any(d.address == "AA:BB:CC:DD:EE:FF" and d.is_cell2jack for d in found)

        ok, msg = await hfp.pair_and_connect("AA:BB:CC:DD:EE:FF")
        assert ok is True
        assert "Cell2Jack" in msg
        assert hfp.status().connected is True

        ok_del, _ = await hfp.forget_device("AA:BB:CC:DD:EE:FF")
        assert ok_del is True
        assert hfp.status().connected is False

    asyncio.run(_run())

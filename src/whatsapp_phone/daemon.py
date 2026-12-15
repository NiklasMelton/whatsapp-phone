"""Main asyncio daemon entrypoint for whatsapp-phone.

Runs the CallOrchestrator, HFP gateway, WhatsApp CDP controller, and passwordless
local Web UI (port 80 by default). Supports --mock mode for macOS/Linux testing
without Cell2Jack or Chromium attached.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path

from whatsapp_phone.audio import MockPromptPlayer, PipeWirePromptPlayer, PromptPlayer
from whatsapp_phone.config import ConfigStore, resolve_state_dir
from whatsapp_phone.hfp.bluez_ag import BlueZHFPGateway
from whatsapp_phone.hfp.interface import HFPBackend
from whatsapp_phone.hfp.mock_hfp import MockHFPBackend
from whatsapp_phone.speed_dial import SpeedDialStore
from whatsapp_phone.state_machine import CallOrchestrator, NetworkSnapshot
from whatsapp_phone.web.app import AppServices, create_app
from whatsapp_phone.whatsapp.controller import PlaywrightWhatsAppController
from whatsapp_phone.whatsapp.interface import WhatsAppController
from whatsapp_phone.whatsapp.mock_whatsapp import MockWhatsAppController
from whatsapp_phone.wifi.manager import NetworkManagerWiFi, WiFiManager
from whatsapp_phone.wifi.mock_wifi import MockWiFiManager

logger = logging.getLogger("whatsapp_phone.daemon")


async def run_daemon(
    *,
    state_dir: Path | None = None,
    mock: bool = False,
    host_override: str | None = None,
    port_override: int | None = None,
) -> None:
    import uvicorn

    resolved_state = resolve_state_dir(state_dir)
    resolved_state.mkdir(parents=True, exist_ok=True)
    config_store = ConfigStore(resolved_state)
    config = config_store.load()
    speed_dial = SpeedDialStore(resolved_state)

    hfp: HFPBackend
    whatsapp: WhatsAppController
    prompts: PromptPlayer
    wifi: WiFiManager

    if mock:
        logger.info("Starting whatsapp-phone in MOCK mode (state_dir=%s)", resolved_state)
        hfp = MockHFPBackend(connected=True, auto_slc=True)
        whatsapp = MockWhatsAppController(linked=False)
        prompts = MockPromptPlayer()
        wifi = MockWiFiManager(connected=True, ssid="MockHomeWiFi", ip_address="192.168.1.42")
    else:
        logger.info("Starting whatsapp-phone appliance daemon (state_dir=%s)", resolved_state)
        hfp = BlueZHFPGateway(config.bluetooth, config.audio)
        whatsapp = PlaywrightWhatsAppController(cdp_url=config.cdp_url, state_dir=resolved_state)
        prompts = PipeWirePromptPlayer(config.audio)
        wifi = NetworkManagerWiFi(config.wifi, state_dir=resolved_state)

    def _network_snapshot() -> NetworkSnapshot:
        st = wifi.cached_status()
        return NetworkSnapshot(
            wifi_connected=st.connected,
            ip_address=st.ip_address,
            ssid=st.ssid,
            ap_mode=st.ap_mode,
        )

    async def _request_wifi_setup() -> None:
        logger.warning("Service code **999# triggered Wi-Fi setup hotspot")
        await wifi.start_ap_mode()

    orchestrator = CallOrchestrator(
        config=config,
        speed_dial=speed_dial,
        hfp=hfp,
        whatsapp=whatsapp,
        prompts=prompts,
        network_provider=_network_snapshot,
        on_wifi_setup_requested=_request_wifi_setup,
    )

    services = AppServices(
        config_store=config_store,
        speed_dial=speed_dial,
        orchestrator=orchestrator,
        hfp=hfp,
        whatsapp=whatsapp,
        prompts=prompts,
        wifi=wifi,
        state_dir=resolved_state,
    )
    app = create_app(services)

    try:
        await wifi.refresh_status()
    except Exception:
        logger.exception("Initial Wi-Fi status refresh failed; continuing to start Web UI")

    try:
        await hfp.start()
    except Exception:
        logger.exception("HFP Bluetooth startup failed; Web UI will still start for diagnostics")

    try:
        await whatsapp.start()
    except Exception:
        logger.exception("WhatsApp CDP startup failed; Web UI will still start for diagnostics")

    bind_host = host_override or config.web_host
    if sys.platform.startswith("linux") and bind_host == "0.0.0.0":
        # Dual-stack IPv4+IPv6 socket on Linux so mDNS AAAA lookups never hang
        bind_host = "::"

    uvi_config = uvicorn.Config(
        app,
        host=bind_host,
        port=port_override if port_override is not None else config.web_port,
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(uvi_config)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    server_task = asyncio.create_task(server.serve())
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done, pending = await asyncio.wait(
            {server_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if stop_task in done:
            server.should_exit = True
            await server_task
        for task in pending:
            task.cancel()
    finally:
        await whatsapp.stop()
        await hfp.stop()
        logger.info("whatsapp-phone daemon stopped cleanly")


def main() -> None:
    parser = argparse.ArgumentParser(description="whatsapp-phone appliance daemon")
    parser.add_argument("--mock", action="store_true", help="Run with mock HFP/WhatsApp/Wi-Fi")
    parser.add_argument("--state-dir", type=Path, default=None, help="Persistent state directory")
    parser.add_argument("--host", type=str, default=None, help="Web UI bind host override")
    parser.add_argument("--port", type=int, default=None, help="Web UI port override")
    parser.add_argument("--log-level", type=str, default="INFO", help="Logging level")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    asyncio.run(
        run_daemon(
            state_dir=args.state_dir,
            mock=args.mock,
            host_override=args.host,
            port_override=args.port,
        )
    )


if __name__ == "__main__":
    main()

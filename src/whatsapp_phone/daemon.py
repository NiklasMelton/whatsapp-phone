"""Main asyncio daemon entrypoint for whatsapp-phone.

Runs the CallOrchestrator, Grandstream HT801 v2 SIP/RTP gateway, WhatsApp CDP
controller, and passwordless local Web UI (port 80 by default). Supports --mock
mode for macOS/Linux testing without an HT801 v2 or Chromium attached.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
from pathlib import Path

from whatsapp_phone.ata.interface import ATABackend
from whatsapp_phone.ata.mock_ata import MockATABackend
from whatsapp_phone.ata.sip_gateway import GrandstreamSIPGateway
from whatsapp_phone.audio import MockPromptPlayer, PipeWirePromptPlayer, PromptPlayer
from whatsapp_phone.config import ConfigStore, resolve_state_dir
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

    ata: ATABackend
    whatsapp: WhatsAppController
    prompts: PromptPlayer
    wifi: WiFiManager

    if mock:
        logger.info("Starting whatsapp-phone in MOCK mode (state_dir=%s)", resolved_state)
        ata = MockATABackend(connected=True)
        whatsapp = MockWhatsAppController(linked=False)
        prompts = MockPromptPlayer()
        wifi = MockWiFiManager(connected=True, ssid="MockHomeWiFi", ip_address="192.168.1.42")
    else:
        logger.info("Starting whatsapp-phone appliance daemon (state_dir=%s)", resolved_state)
        ata = GrandstreamSIPGateway(config.ata, config.audio)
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

    async def _refresh_network_snapshot() -> NetworkSnapshot:
        st = await wifi.refresh_status()
        return NetworkSnapshot(
            wifi_connected=st.connected,
            ip_address=st.ip_address,
            ssid=st.ssid,
            ap_mode=st.ap_mode,
        )

    async def _request_wifi_setup() -> bool:
        logger.warning("Service code **999# triggered Wi-Fi setup hotspot")
        st = await wifi.start_ap_mode()
        return st.ap_mode

    orchestrator = CallOrchestrator(
        config=config,
        speed_dial=speed_dial,
        ata=ata,
        whatsapp=whatsapp,
        prompts=prompts,
        network_provider=_network_snapshot,
        network_refresh_provider=_refresh_network_snapshot,
        on_wifi_setup_requested=_request_wifi_setup,
    )

    services = AppServices(
        config_store=config_store,
        speed_dial=speed_dial,
        orchestrator=orchestrator,
        ata=ata,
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

    # Reapply persisted audio speaker volume & microphone gain on every boot
    try:
        await prompts.set_speaker_volume(config.audio.speaker_volume)
        await prompts.set_mic_gain(config.audio.mic_gain)
    except Exception:
        logger.exception("Initial PipeWire volume/gain restore failed; continuing")

    ata_started = False
    try:
        await ata.start()
        ata_started = True
    except Exception:
        logger.exception("HT801 v2 SIP gateway startup failed; will retry in background")

    try:
        await whatsapp.start()
    except Exception:
        logger.exception("WhatsApp CDP startup failed; Web UI will still start for diagnostics")

    uvi_config = uvicorn.Config(
        app,
        host=host_override or config.web_host,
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
    ata_sync_task = asyncio.create_task(_ata_provision_sync_loop(services, stop_event))
    wifi_refresh_task = asyncio.create_task(_wifi_status_refresh_loop(wifi, stop_event))
    ata_retry_task: asyncio.Task[None] | None = (
        None if ata_started else asyncio.create_task(_ata_start_retry_loop(ata, stop_event))
    )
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
        for bg_task in (ata_sync_task, wifi_refresh_task, ata_retry_task):
            if bg_task is not None:
                bg_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bg_task
        await whatsapp.stop()
        await ata.stop()
        logger.info("whatsapp-phone daemon stopped cleanly")


async def _wifi_status_refresh_loop(wifi: WiFiManager, stop_event: asyncio.Event) -> None:
    """Keep cached Wi-Fi status fresh independently of Web UI polling."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10.0)
            return
        except TimeoutError:
            pass
        try:
            await wifi.refresh_status()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error refreshing Wi-Fi status in background")


async def _ata_start_retry_loop(ata: ATABackend, stop_event: asyncio.Event) -> None:
    """Retry starting the SIP gateway if initial socket bind failed at boot."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5.0)
            return
        except TimeoutError:
            pass
        try:
            await ata.start()
            logger.info("HT801 v2 SIP gateway started after retry")
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Retrying HT801 v2 SIP gateway startup in 5s...")


async def _ata_provision_sync_loop(services: AppServices, stop_event: asyncio.Event) -> None:
    """Push SIP check-sync automatically when cfg.xml changes after an update or settings edit."""
    last_attempted_hash: str | None = None
    last_attempt_ts: float = 0.0
    retry_interval_sec = 300.0
    while not stop_event.is_set():
        await asyncio.sleep(15.0)
        if stop_event.is_set():
            return
        try:
            if services.orchestrator.is_busy_for_update:
                continue
            if not services.ata.status().registered:
                continue
            if not services.ata_needs_reprovision():
                continue
            cur_hash = services.provision_xml_hash()
            now = asyncio.get_running_loop().time()
            if cur_hash == last_attempted_hash and (now - last_attempt_ts) < retry_interval_sec:
                continue
            last_attempted_hash = cur_hash
            last_attempt_ts = now
            ok, msg = await services.sync_ata_config()
            logger.info("Automatic HT801 v2 config sync -> ok=%s (%s)", ok, msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in automatic HT801 v2 provisioning sync loop")


def main() -> None:
    parser = argparse.ArgumentParser(description="whatsapp-phone appliance daemon")
    parser.add_argument("--mock", action="store_true", help="Run with mock ATA/WhatsApp/Wi-Fi")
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

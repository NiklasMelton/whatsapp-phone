"""Root Wi-Fi connectivity supervisor and privileged Unix-socket control server.

- Serves privileged Wi-Fi and system control actions immediately on boot over a
  restricted Unix-domain socket (`/run/whatsapp-phone-control/control.sock`).
- Supervises Wi-Fi continuously:
  * On boot: waits up to `boot_connect_timeout_sec` (default 60s) for saved Wi-Fi.
  * In AP mode: if saved Wi-Fi profiles exist and no setup client is connected,
    periodically retries saved Wi-Fi so whole-house power outages self-heal
    automatically even when the home router boots slower than the Pi.
  * In client mode: recovers automatically from sustained Wi-Fi drops.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import shutil
import signal
import time
from pathlib import Path
from typing import Any

from whatsapp_phone.config import (
    ConfigStore,
    resolve_control_socket_path,
    resolve_state_dir,
)
from whatsapp_phone.wifi.control_ipc import ControlSocketServer
from whatsapp_phone.wifi.manager import NetworkManagerWiFi, wifi_connect_result_to_dict

logger = logging.getLogger("whatsapp_phone.wifi_watchdog")


def _spawn_delayed_systemctl(*args: str, delay_sec: float = 0.25) -> None:
    """Schedule a systemctl invocation after returning the IPC response to the caller."""

    async def _run() -> None:
        await asyncio.sleep(delay_sec)
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            logger.warning(
                "systemctl %s exited %d: %s",
                " ".join(args),
                proc.returncode,
                stderr.decode("utf-8", errors="ignore").strip(),
            )

    asyncio.create_task(_run())


async def run_watchdog(
    *,
    state_dir: Path | None = None,
    socket_path: Path | None = None,
    wifi_override: NetworkManagerWiFi | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    resolved_state = resolve_state_dir(state_dir)
    resolved_state.mkdir(parents=True, exist_ok=True)
    config = ConfigStore(resolved_state).load()
    resolved_sock = resolve_control_socket_path(resolved_state, socket_path)
    wifi = wifi_override or NetworkManagerWiFi(
        config.wifi, state_dir=resolved_state, control_socket_path=resolved_sock
    )

    if stop_event is None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop_event.set)

    # Track when AP mode was manually requested vs entered due to boot/outage fallback
    manual_ap_until: float = 0.0
    wifi_op_lock = asyncio.Lock()

    async def _handle_control_request(req: dict[str, Any]) -> dict[str, Any]:
        nonlocal manual_ap_until
        action = str(req.get("action", "")).strip()
        logger.info("Processing privileged control action=%s", action)

        if action == "status":
            st = await wifi.refresh_status()
            return {
                "ok": True,
                "success": True,
                "connected": st.connected,
                "ap_mode": st.ap_mode,
                "ssid": st.ssid,
                "ip_address": st.ip_address,
            }

        if action == "start_ap":
            async with wifi_op_lock:
                st = await wifi.start_ap_mode_privileged()
                manual_ap_until = time.monotonic() + max(300.0, config.wifi.ap_retry_interval_sec)
            return {
                "ok": st.ap_mode,
                "success": st.ap_mode,
                "ap_mode": st.ap_mode,
                "ssid": st.ssid,
                "ip_address": st.ip_address,
                "message": "Setup hotspot started."
                if st.ap_mode
                else (st.last_message or "Failed to start setup hotspot."),
            }

        if action == "forget_current_wifi":
            async with wifi_op_lock:
                st = await wifi.forget_current_wifi_and_start_ap_privileged()
                manual_ap_until = time.monotonic() + max(300.0, config.wifi.ap_retry_interval_sec)
            return {
                "ok": st.ap_mode,
                "success": st.ap_mode,
                "ap_mode": st.ap_mode,
                "ssid": st.ssid,
                "ip_address": st.ip_address,
                "message": (
                    f"Forgot active Wi-Fi. Connect to '{st.ssid}' ({st.ip_address})."
                    if st.ap_mode
                    else (st.last_message or "Failed to start setup hotspot.")
                ),
            }

        if action in {"forget_wifi", "forget_all_wifi"}:
            async with wifi_op_lock:
                st = await wifi.forget_wifi_and_start_ap_privileged()
                manual_ap_until = time.monotonic() + max(300.0, config.wifi.ap_retry_interval_sec)
            return {
                "ok": st.ap_mode,
                "success": st.ap_mode,
                "ap_mode": st.ap_mode,
                "ssid": st.ssid,
                "ip_address": st.ip_address,
                "message": (
                    f"Forgot all saved Wi-Fi networks. Connect to '{st.ssid}' ({st.ip_address})."
                    if st.ap_mode
                    else (st.last_message or "Failed to start setup hotspot.")
                ),
            }

        if action == "connect":
            async with wifi_op_lock:
                result = await wifi.connect_with_rollback_privileged(
                    str(req.get("ssid", "")),
                    str(req.get("password", "")),
                )
                if result.success:
                    manual_ap_until = 0.0
            return {"ok": result.success, **wifi_connect_result_to_dict(result)}

        if action == "restart_service":
            _spawn_delayed_systemctl("restart", "whatsapp-phone.service")
            return {
                "ok": True,
                "success": True,
                "message": "Restarting phone service (takes ~5 seconds)...",
            }

        if action == "restart_browser":
            _spawn_delayed_systemctl(
                "restart",
                "whatsapp-phone-audio.service",
                "whatsapp-phone-browser.service",
                "whatsapp-phone.service",
            )
            return {
                "ok": True,
                "success": True,
                "message": "Restarting audio stack, browser, and phone service (~10 seconds)...",
            }

        if action == "reboot":
            _spawn_delayed_systemctl("reboot")
            return {
                "ok": True,
                "success": True,
                "message": "Rebooting Raspberry Pi (back online in ~30 seconds)...",
            }

        if action == "power_cycle_ata_usb":
            asyncio.create_task(_power_cycle_pi_usb_ports())
            return {
                "ok": True,
                "success": True,
                "message": (
                    "Power-cycling Raspberry Pi USB-A ports for 3 seconds to reboot HT801 v2 "
                    "(re-registers in ~20 seconds)..."
                ),
            }

        if action == "trigger_update":
            _spawn_delayed_systemctl("start", "--no-block", "whatsapp-phone-updater.service")
            return {
                "ok": True,
                "success": True,
                "message": "Update check started in the background.",
            }

        return {"ok": False, "success": False, "message": f"Unknown action: {action!r}"}

    server = ControlSocketServer(resolved_sock, _handle_control_request)
    await server.start()

    async def _connectivity_supervisor() -> None:
        # 1. Boot grace window: wait up to boot_connect_timeout_sec for saved Wi-Fi
        deadline = time.monotonic() + config.wifi.boot_connect_timeout_sec
        connected = False
        while time.monotonic() < deadline and not stop_event.is_set():
            async with wifi_op_lock:
                st = await wifi.refresh_status()
            if st.connected and st.ip_address:
                logger.info("Connected to saved Wi-Fi '%s' (%s)", st.ssid, st.ip_address)
                connected = True
                break
            await asyncio.sleep(2.0)

        if not connected and not stop_event.is_set():
            async with wifi_op_lock:
                st = await wifi.refresh_status()
                if not st.connected and not st.ap_mode:
                    logger.warning(
                        "No Wi-Fi connected within %ds after boot; starting '%s' setup hotspot",
                        config.wifi.boot_connect_timeout_sec,
                        config.wifi.ap_ssid,
                    )
                    await wifi.start_ap_mode_privileged()

        # 2. Continuous recovery loop (handles slow-booting routers & post-boot drops)
        last_ap_retry = time.monotonic()
        offline_since: float | None = None
        poll_sec = 15.0

        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_sec)
                break
            except TimeoutError:
                pass

            if wifi_op_lock.locked():
                continue

            now = time.monotonic()
            async with wifi_op_lock:
                st = await wifi.refresh_status()
                if st.connected and st.ip_address:
                    offline_since = None
                    continue

                if st.ap_mode:
                    offline_since = None
                    if now < manual_ap_until:
                        continue
                    if (now - last_ap_retry) < config.wifi.ap_retry_interval_sec:
                        continue
                    if not await wifi.has_saved_wifi_profiles():
                        last_ap_retry = now
                        continue
                    if await wifi.has_active_ap_clients():
                        logger.info("Skipping saved-Wi-Fi retry while a setup client is connected")
                        last_ap_retry = now
                        continue

                    logger.info(
                        "AP mode idle with saved Wi-Fi profiles; retrying saved home Wi-Fi..."
                    )
                    last_ap_retry = now
                    reconn = await wifi.try_reconnect_saved_wifi(timeout_sec=25.0)
                    if reconn.connected and reconn.ip_address:
                        logger.info(
                            "Recovered saved Wi-Fi '%s' (%s) automatically after outage!",
                            reconn.ssid,
                            reconn.ip_address,
                        )
                    else:
                        logger.info("Saved Wi-Fi still unavailable; resuming setup hotspot")
                        await wifi.start_ap_mode_privileged()
                else:
                    # Neither connected nor in AP mode (post-boot Wi-Fi drop)
                    if offline_since is None:
                        offline_since = now
                    elif (now - offline_since) >= config.wifi.offline_ap_fallback_sec:
                        logger.warning(
                            "Wi-Fi offline for %.0fs; attempting reconnect before AP fallback",
                            now - offline_since,
                        )
                        reconn = await wifi.try_reconnect_saved_wifi(timeout_sec=25.0)
                        if reconn.connected and reconn.ip_address:
                            logger.info(
                                "Reconnected to saved Wi-Fi '%s' (%s)",
                                reconn.ssid,
                                reconn.ip_address,
                            )
                            offline_since = None
                        else:
                            await wifi.start_ap_mode_privileged()
                            last_ap_retry = time.monotonic()
                            offline_since = None

    supervisor_task = asyncio.create_task(_connectivity_supervisor())
    try:
        await stop_event.wait()
    finally:
        supervisor_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await supervisor_task
        await server.stop()
        await wifi.stop_ap_mode_privileged()


async def _power_cycle_pi_usb_ports(off_seconds: float = 3.0) -> None:
    """Power-cycle Raspberry Pi 4B USB-A VBUS (both USB 2.0 hub 1-1 and USB 3.0 hub 2)."""
    uhubctl = shutil.which("uhubctl")
    if not uhubctl:
        logger.error("Cannot power-cycle HT801 USB port: uhubctl is not installed")
        return

    async def _set_hub(location: str, state: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            uhubctl,
            "-l",
            location,
            "-a",
            state,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="ignore").strip()
            logger.warning(
                "uhubctl -l %s -a %s exited %d: %s", location, state, proc.returncode, err
            )

    logger.warning("Power-cycling Raspberry Pi USB-A ports via uhubctl for %.1fs", off_seconds)
    try:
        await _set_hub("1-1", "0")
        await _set_hub("2", "0")
        await asyncio.sleep(max(1.0, off_seconds))
    finally:
        await _set_hub("1-1", "1")
        await _set_hub("2", "1")
    logger.info("Restored Raspberry Pi USB-A power via uhubctl")


def main() -> None:
    parser = argparse.ArgumentParser(description="whatsapp-phone Wi-Fi watchdog & AP controller")
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--socket-path", type=Path, default=None)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    asyncio.run(run_watchdog(state_dir=args.state_dir, socket_path=args.socket_path))


if __name__ == "__main__":
    main()

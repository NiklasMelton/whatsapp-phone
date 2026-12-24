"""Root Wi-Fi boot watchdog and privileged IPC executor.

On boot: waits up to 30 seconds for saved Wi-Fi to connect; if offline, starts
the 'WhatsAppPhone-Setup' captive portal hotspot automatically.
Also listens for atomic IPC commands from the non-root Web UI / **999# code.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import shutil
import signal
import time
from pathlib import Path
from typing import Any

from whatsapp_phone.config import ConfigStore, atomic_write_json, resolve_state_dir
from whatsapp_phone.wifi.manager import NetworkManagerWiFi, wifi_connect_result_to_dict

logger = logging.getLogger("whatsapp_phone.wifi_watchdog")


async def run_watchdog(*, state_dir: Path | None = None) -> None:
    resolved_state = resolve_state_dir(state_dir)
    resolved_state.mkdir(parents=True, exist_ok=True)
    config = ConfigStore(resolved_state).load()
    wifi = NetworkManagerWiFi(config.wifi, state_dir=resolved_state)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    # 1. Boot grace window: wait up to boot_connect_timeout_sec for saved Wi-Fi
    deadline = time.monotonic() + config.wifi.boot_connect_timeout_sec
    connected = False
    while time.monotonic() < deadline and not stop_event.is_set():
        st = await wifi.refresh_status()
        if st.connected and st.ip_address:
            logger.info("Connected to saved Wi-Fi '%s' (%s)", st.ssid, st.ip_address)
            connected = True
            break
        await asyncio.sleep(2.0)

    if not connected and not stop_event.is_set():
        logger.warning(
            "No Wi-Fi connected within %ds after boot; starting '%s' captive portal",
            config.wifi.boot_connect_timeout_sec,
            config.wifi.ap_ssid,
        )
        await wifi.start_ap_mode_privileged()

    # 2. IPC command loop (from Web UI & **999# handset service code)
    cmd_path = resolved_state / "wifi_command.json"
    res_path = resolved_state / "wifi_result.json"
    sys_cmd_path = resolved_state / "system_command.json"
    last_req_id: str | None = None

    while not stop_event.is_set():
        if sys_cmd_path.is_file():
            try:
                sys_cmd: dict[str, Any] = json.loads(sys_cmd_path.read_text(encoding="utf-8"))
                sys_cmd_path.unlink(missing_ok=True)
                sys_action = str(sys_cmd.get("action", ""))
                logger.warning("Executing privileged system action from Web UI: %s", sys_action)
                if sys_action == "restart_service":
                    await asyncio.create_subprocess_exec(
                        "systemctl", "restart", "whatsapp-phone.service"
                    )
                elif sys_action == "restart_browser":
                    await asyncio.create_subprocess_exec(
                        "systemctl",
                        "restart",
                        "whatsapp-phone-audio.service",
                        "whatsapp-phone-browser.service",
                        "whatsapp-phone.service",
                    )
                elif sys_action == "reboot":
                    await asyncio.create_subprocess_exec("systemctl", "reboot")
                elif sys_action == "power_cycle_ata_usb":
                    await _power_cycle_pi_usb_ports()
            except Exception as exc:
                logger.exception("Error processing system IPC command: %s", exc)

        if cmd_path.is_file():
            try:
                cmd: dict[str, Any] = json.loads(cmd_path.read_text(encoding="utf-8"))
                req_id = str(cmd.get("request_id", ""))
                if req_id and req_id != last_req_id:
                    last_req_id = req_id
                    action = str(cmd.get("action", ""))
                    logger.info("Processing Wi-Fi IPC command action=%s req=%s", action, req_id)
                    if action == "start_ap":
                        st = await wifi.start_ap_mode_privileged()
                        atomic_write_json(
                            res_path,
                            {
                                "request_id": req_id,
                                "success": True,
                                "ap_mode": st.ap_mode,
                                "ssid": st.ssid,
                                "ip_address": st.ip_address,
                                "message": "Setup hotspot started.",
                            },
                        )
                    elif action == "forget_wifi":
                        st = await wifi.forget_wifi_and_start_ap_privileged()
                        atomic_write_json(
                            res_path,
                            {
                                "request_id": req_id,
                                "success": True,
                                "ap_mode": st.ap_mode,
                                "ssid": st.ssid,
                                "ip_address": st.ip_address,
                                "message": (
                                    f"Forgot saved Wi-Fi. Connect to '{st.ssid}' ({st.ip_address})."
                                ),
                            },
                        )
                    elif action == "connect":
                        result = await wifi.connect_with_rollback_privileged(
                            str(cmd.get("ssid", "")),
                            str(cmd.get("password", "")),
                        )
                        atomic_write_json(
                            res_path,
                            {"request_id": req_id, **wifi_connect_result_to_dict(result)},
                        )
                    cmd_path.unlink(missing_ok=True)
            except Exception as exc:
                logger.exception("Error processing Wi-Fi IPC command: %s", exc)
        await asyncio.sleep(0.5)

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
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    asyncio.run(run_watchdog(state_dir=args.state_dir))


if __name__ == "__main__":
    main()

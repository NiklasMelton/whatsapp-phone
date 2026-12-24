"""Privileged Unix-domain control socket IPC between daemon and root watchdog.

Replaces fragile shared JSON command files (which suffered from `0600` cross-user
permission errors, concurrent overwrites, plaintext Wi-Fi credentials on SD card,
and stale reboot/forget replay after crashes).
"""

from __future__ import annotations

import asyncio
import contextlib
import grp
import json
import logging
import os
import pwd
import socket
import struct
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 8192

ALLOWED_ACTIONS = frozenset(
    {
        "start_ap",
        "connect",
        "forget_wifi",
        "forget_current_wifi",
        "forget_all_wifi",
        "restart_service",
        "restart_browser",
        "reboot",
        "power_cycle_ata_usb",
        "trigger_update",
        "status",
    }
)

ActionHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def _get_peer_uid(sock: socket.socket) -> int | None:
    """Return peer UID via Linux SO_PEERCRED (or BSD getpeereid), or None if unavailable."""
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is not None:
        try:
            creds = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", creds)
            return int(uid)
        except OSError:
            return None
    if hasattr(os, "getpeereid"):
        try:
            uid, _gid = os.getpeereid(sock.fileno())  # type: ignore[attr-defined]
            return int(uid)
        except OSError:
            return None
    return None


def _allowed_peer_uids(app_user: str = "whatsapp-phone") -> set[int]:
    uids: set[int] = {0, os.geteuid()}
    with contextlib.suppress(KeyError):
        uids.add(pwd.getpwnam(app_user).pw_uid)
    return uids


class ControlSocketServer:
    """Serialized root-owned Unix-domain socket server for privileged appliance actions."""

    def __init__(
        self,
        socket_path: Path,
        handler: ActionHandler,
        *,
        app_group: str = "whatsapp-phone",
        app_user: str = "whatsapp-phone",
    ) -> None:
        self.socket_path = socket_path
        self._handler = handler
        self._app_group = app_group
        self._allowed_uids = _allowed_peer_uids(app_user)
        self._op_lock = asyncio.Lock()
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink(missing_ok=True)

        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
        )
        self._apply_socket_permissions()
        logger.info("Privileged control socket listening on %s", self.socket_path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(OSError):
            self.socket_path.unlink(missing_ok=True)

    def _apply_socket_permissions(self) -> None:
        with contextlib.suppress(OSError):
            os.chmod(self.socket_path.parent, 0o750)
            os.chmod(self.socket_path, 0o660)
        if os.geteuid() == 0:
            with contextlib.suppress(KeyError, OSError):
                gid = grp.getgrnam(self._app_group).gr_gid
                os.chown(self.socket_path.parent, 0, gid)
                os.chown(self.socket_path, 0, gid)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            sock = writer.get_extra_info("socket")
            if isinstance(sock, socket.socket):
                peer_uid = _get_peer_uid(sock)
                if peer_uid is not None and peer_uid not in self._allowed_uids:
                    logger.warning("Rejected control socket peer uid=%d", peer_uid)
                    await self._write_reply(
                        writer, {"ok": False, "success": False, "message": "Permission denied."}
                    )
                    return

            raw_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not raw_line:
                return
            if len(raw_line) > MAX_REQUEST_BYTES:
                await self._write_reply(
                    writer, {"ok": False, "success": False, "message": "Request too large."}
                )
                return

            try:
                req = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                await self._write_reply(
                    writer, {"ok": False, "success": False, "message": "Invalid JSON request."}
                )
                return

            if not isinstance(req, dict):
                await self._write_reply(
                    writer, {"ok": False, "success": False, "message": "Request must be an object."}
                )
                return

            action = str(req.get("action", "")).strip()
            if action not in ALLOWED_ACTIONS:
                await self._write_reply(
                    writer,
                    {"ok": False, "success": False, "message": f"Unsupported action: {action!r}"},
                )
                return

            # Status queries are read-only and do not wait on slow Wi-Fi operations
            if action == "status":
                reply = await self._handler(req)
                await self._write_reply(writer, reply)
                return

            if self._op_lock.locked():
                await self._write_reply(
                    writer,
                    {
                        "ok": False,
                        "success": False,
                        "busy": True,
                        "message": "Another Wi-Fi or system operation is already in progress.",
                    },
                )
                return

            async with self._op_lock:
                try:
                    reply = await self._handler(req)
                except Exception as exc:
                    logger.exception("Control socket handler failed for action=%s", action)
                    reply = {
                        "ok": False,
                        "success": False,
                        "message": f"Control action '{action}' failed: {exc}",
                    }
            await self._write_reply(writer, reply)
        except TimeoutError:
            return
        except Exception:
            logger.exception("Unhandled control socket client error")
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _write_reply(
        self, writer: asyncio.StreamWriter, payload: dict[str, Any]
    ) -> None:
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        writer.write(encoded)
        await writer.drain()


async def send_control_request(
    socket_path: Path,
    payload: dict[str, Any],
    *,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Send a single JSON request over the root watchdog Unix socket and await its reply."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(socket_path)),
            timeout=min(5.0, timeout_sec),
        )
    except (OSError, TimeoutError) as exc:
        return {
            "ok": False,
            "success": False,
            "rolled_back_to_ap": False,
            "message": f"Wi-Fi/system control service unavailable ({exc}).",
        }

    try:
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        writer.write(line)
        await asyncio.wait_for(writer.drain(), timeout=min(5.0, timeout_sec))
        raw_reply = await asyncio.wait_for(reader.readline(), timeout=timeout_sec)
        if not raw_reply:
            return {
                "ok": False,
                "success": False,
                "rolled_back_to_ap": False,
                "message": "Control service closed connection before replying.",
            }
        data = json.loads(raw_reply.decode("utf-8"))
        if isinstance(data, dict):
            return data
        return {
            "ok": False,
            "success": False,
            "rolled_back_to_ap": False,
            "message": "Control service returned invalid response.",
        }
    except (OSError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "success": False,
            "rolled_back_to_ap": False,
            "message": f"Control request timed out or failed ({exc}).",
        }
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

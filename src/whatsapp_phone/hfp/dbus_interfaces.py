"""BlueZ D-Bus ServiceInterface definitions for dbus-fast.

NOTE: Intentionally does NOT use `from __future__ import annotations` because
dbus-fast inspects raw function annotations at class-creation time for D-Bus
type signatures ("o", "h", "s", "u", "a{sv}") and treats missing return
annotations as empty D-Bus out-signature "".
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)


def build_bluez_interfaces(gateway: Any) -> tuple[Any, Any]:
    """Instantiate BlueZ Profile1 and Agent1 ServiceInterface objects."""
    from dbus_fast.service import ServiceInterface, method

    class BlueZProfile1Interface(ServiceInterface):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__("org.bluez.Profile1")

        @method()
        def Release(self):  # type: ignore[no-untyped-def]
            logger.warning("BlueZ released HFP AG profile; will auto-re-register")
            if hasattr(gateway, "_on_profile_released"):
                gateway._on_profile_released()

        @method()
        def NewConnection(  # type: ignore[no-untyped-def]
            self,
            device: "o",  # type: ignore[name-defined]  # noqa: F821
            fd: "h",  # type: ignore[name-defined]  # noqa: F821
            fd_properties: "a{sv}",  # type: ignore[valid-type]  # noqa: F821
        ):
            logger.info("BlueZ HFP NewConnection from %s (fd=%s)", device, fd)
            gateway._on_new_connection(str(device), int(fd), dict(fd_properties))

        @method()
        def RequestDisconnection(  # type: ignore[no-untyped-def]
            self,
            device: "o",  # type: ignore[name-defined]  # noqa: F821
        ):
            logger.info("BlueZ HFP RequestDisconnection for %s", device)
            gateway._on_disconnection(str(device))

    class HeadlessPairingAgentInterface(ServiceInterface):  # type: ignore[misc]
        """Auto-accepts Just Works / PIN 0000 pairing for headless Cell2Jack setup."""

        def __init__(self) -> None:
            super().__init__("org.bluez.Agent1")

        @method()
        def Release(self):  # type: ignore[no-untyped-def]
            logger.info("BlueZ pairing agent released")

        @method()
        def RequestPinCode(  # type: ignore[no-untyped-def]
            self,
            device: "o",  # type: ignore[name-defined]  # noqa: F821
        ) -> "s":  # type: ignore[name-defined]  # noqa: F821
            logger.info("BlueZ RequestPinCode for %s -> 0000", device)
            return "0000"

        @method()
        def RequestPasskey(  # type: ignore[no-untyped-def]
            self,
            device: "o",  # type: ignore[name-defined]  # noqa: F821
        ) -> "u":  # type: ignore[name-defined]  # noqa: F821
            logger.info("BlueZ RequestPasskey for %s -> 0", device)
            return 0

        @method()
        def RequestConfirmation(  # type: ignore[no-untyped-def]
            self,
            device: "o",  # type: ignore[name-defined]  # noqa: F821
            passkey: "u",  # type: ignore[name-defined]  # noqa: F821
        ):
            logger.info("BlueZ auto-confirming pairing for %s (passkey=%s)", device, passkey)

        @method()
        def RequestAuthorization(  # type: ignore[no-untyped-def]
            self,
            device: "o",  # type: ignore[name-defined]  # noqa: F821
        ):
            logger.info("BlueZ auto-authorizing device %s", device)

        @method()
        def AuthorizeService(  # type: ignore[no-untyped-def]
            self,
            device: "o",  # type: ignore[name-defined]  # noqa: F821
            uuid: "s",  # type: ignore[name-defined]  # noqa: F821
        ):
            logger.info("BlueZ auto-authorizing service %s for %s", uuid, device)

        @method()
        def Cancel(self):  # type: ignore[no-untyped-def]
            logger.info("BlueZ pairing canceled")

    return BlueZProfile1Interface(), HeadlessPairingAgentInterface()

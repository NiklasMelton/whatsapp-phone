"""whatsapp-phone: Turnkey Raspberry Pi 4 + Grandstream HT801 v2 WhatsApp Voice Phone."""

from __future__ import annotations

from whatsapp_phone.paths import resolve_release_root

__all__ = ["__version__", "get_version"]


def get_version() -> str:
    """Return the package version from the release VERSION file or fallback."""
    version_file = resolve_release_root(__file__) / "VERSION"
    if version_file.is_file():
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    return "0.1.0"


__version__ = get_version()

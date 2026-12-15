"""whatsapp-phone: Turnkey Raspberry Pi 4 + Cell2Jack WhatsApp Voice Phone."""

from __future__ import annotations

from pathlib import Path

__all__ = ["__version__", "get_version"]


def get_version() -> str:
    """Return the package version from the repository VERSION file or fallback."""
    version_file = Path(__file__).resolve().parents[2] / "VERSION"
    if version_file.is_file():
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
            return text
    return "0.1.0"


__version__ = get_version()

"""Schema-validated loader for externalized WhatsApp Web DOM selectors."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class SelectorBundle:
    schema_version: int
    updated_at: str
    urls: dict[str, str]
    app_state: dict[str, tuple[str, ...]]
    linking_phone_number: dict[str, tuple[str, ...]]
    chat_and_dial: dict[str, tuple[str, ...]]
    call_controls: dict[str, tuple[str, ...]]

    def send_url(self, e164_phone: str) -> str:
        digits = "".join(ch for ch in e164_phone if ch.isdigit())
        template = self.urls.get("send_phone", "https://web.whatsapp.com/send?phone={phone_digits}")
        return template.format(phone_digits=digits)


def default_selectors_path() -> Path:
    return Path(__file__).resolve().parents[3] / "selectors.json"


def load_selectors(path: Path | str | None = None) -> SelectorBundle:
    """Load and validate selectors.json."""
    target = Path(path) if path is not None else default_selectors_path()
    raw: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))

    schema_version = int(raw.get("schema_version", 0))
    if schema_version < 1:
        raise ValueError(f"Unsupported selectors.json schema_version: {schema_version}")

    def _group(name: str) -> dict[str, tuple[str, ...]]:
        section = raw.get(name)
        if not isinstance(section, dict):
            raise ValueError(f"selectors.json missing required section '{name}'")
        parsed: dict[str, tuple[str, ...]] = {}
        for key, value in section.items():
            if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
                raise ValueError(f"selectors.json '{name}.{key}' must be a list of selector strings")
            parsed[key] = tuple(value)
        return parsed

    urls_raw = raw.get("urls")
    if not isinstance(urls_raw, dict):
        raise ValueError("selectors.json missing required section 'urls'")
    urls = {str(k): str(v) for k, v in urls_raw.items()}

    return SelectorBundle(
        schema_version=schema_version,
        updated_at=str(raw.get("updated_at", "")),
        urls=urls,
        app_state=_group("app_state"),
        linking_phone_number=_group("linking_phone_number"),
        chat_and_dial=_group("chat_and_dial"),
        call_controls=_group("call_controls"),
    )

#!/usr/bin/env python3
"""Generate friendly 16 kHz mono WAV voice prompts + IP address digit clips.

Supports macOS (`say` + `afconvert`) or Linux (`espeak-ng`). Run once during
release packaging or install so the appliance works 100% offline.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MANIFEST_FILENAME = ".prompts_manifest.json"

PROMPTS: dict[str, str] = {
    "whatsapp_not_linked": (
        "WhatsApp is not linked yet. Please open whatsapp phone dot local on your mobile phone."
    ),
    "number_not_on_whatsapp": "Sorry, that phone number is not on WhatsApp.",
    "no_internet": (
        "There is no internet connection. Please dial star star 9 9 9 hash to set up Wi-Fi."
    ),
    "call_failed": "Sorry, that call could not be placed. Please hang up and try again.",
    "wifi_setup_started": (
        "Wi-Fi setup mode has started. On your mobile phone, connect to WhatsApp Phone Setup."
    ),
    "invalid_number": "That number could not be dialed. Please check the number and try again.",
    "ready": "WhatsApp Phone is connected and ready.",
}

DIGITS: dict[str, str] = {
    "0": "zero",
    "1": "one",
    "2": "two",
    "3": "three",
    "4": "four",
    "5": "five",
    "6": "six",
    "7": "seven",
    "8": "eight",
    "9": "nine",
    "dot": "dot",
}


def synthesize_wav(text: str, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("say") and shutil.which("afconvert"):
        with tempfile.NamedTemporaryFile(suffix=".aiff", delete=False) as tmp:
            aiff_path = Path(tmp.name)
        try:
            subprocess.run(["say", "-v", "Moira", "-o", str(aiff_path), text], check=True)
        except subprocess.CalledProcessError:
            subprocess.run(["say", "-o", str(aiff_path), text], check=True)
        try:
            subprocess.run(
                [
                    "afconvert",
                    "-f",
                    "WAVE",
                    "-d",
                    "LEI16@16000",
                    "-c",
                    "1",
                    str(aiff_path),
                    str(out_path),
                ],
                check=True,
            )
        finally:
            aiff_path.unlink(missing_ok=True)
    elif shutil.which("espeak-ng"):
        subprocess.run(
            ["espeak-ng", "-v", "en-gb", "-s", "145", "-w", str(out_path), text],
            check=True,
        )
    else:
        raise RuntimeError("Need either macOS 'say'+'afconvert' or Linux 'espeak-ng'")


def _load_manifest(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _write_manifest(path: Path, data: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def generate_all_prompts(root: Path, *, force: bool = False) -> tuple[int, int]:
    """Generate missing or changed WAV prompts under `root`.

    Returns ``(generated_count, skipped_count)``.
    """
    manifest_path = root / MANIFEST_FILENAME
    previous = {} if force else _load_manifest(manifest_path)

    expected: dict[str, str] = {}
    for name, text in PROMPTS.items():
        expected[f"{name}.wav"] = text
    for name, text in DIGITS.items():
        expected[f"digits/{name}.wav"] = text

    generated = 0
    skipped = 0
    updated_manifest: dict[str, str] = {}

    for rel_path, text in expected.items():
        out_path = root / rel_path
        if (
            not force
            and previous.get(rel_path) == text
            and out_path.is_file()
            and out_path.stat().st_size > 0
        ):
            skipped += 1
        else:
            synthesize_wav(text, out_path)
            generated += 1
        updated_manifest[rel_path] = text

    if generated > 0 or previous != updated_manifest:
        _write_manifest(manifest_path, updated_manifest)

    return generated, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate offline WAV voice prompts.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate all WAV prompts even if already up to date.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Target directory for WAV prompts (defaults to <repo>/assets/prompts).",
    )
    args = parser.parse_args(argv)

    root = args.output_dir or (Path(__file__).resolve().parents[1] / "assets" / "prompts")
    generated, skipped = generate_all_prompts(root, force=args.force)
    if generated == 0:
        print(f"All {skipped} WAV prompts already up to date in {root}")
    else:
        print(f"Generated {generated} WAV prompt(s) ({skipped} already up to date) in {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

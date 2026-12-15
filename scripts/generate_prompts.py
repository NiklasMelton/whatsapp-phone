#!/usr/bin/env python3
"""Generate friendly 16 kHz mono WAV voice prompts + IP address digit clips.

Supports macOS (`say` + `afconvert`) or Linux (`espeak-ng`). Run once during
release packaging or install so the appliance works 100% offline.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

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


def main() -> int:
    root = Path(__file__).resolve().parents[1] / "assets" / "prompts"
    for name, text in PROMPTS.items():
        synthesize_wav(text, root / f"{name}.wav")
    for name, text in DIGITS.items():
        synthesize_wav(text, root / "digits" / f"{name}.wav")
    print(f"Generated {len(PROMPTS) + len(DIGITS)} WAV prompts in {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

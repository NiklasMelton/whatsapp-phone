#!/usr/bin/env python3
"""Generate friendly 16 kHz mono WAV voice prompts + IP address digit clips.

Supports neural Kokoro-82M (`kokoro-onnx`, default voice `bf_emma` with sad
tone for error prompts and neutral tone for informational prompts), macOS
(`say` + `afconvert`), or Linux (`espeak-ng`). Pre-generated WAV files are
committed under `assets/prompts/` so the appliance works 100% offline with
natural neural speech and CI/installers only synthesize missing or modified
clips.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = ".prompts_manifest.json"
TARGET_SAMPLE_RATE = 16000
DEFAULT_KOKORO_VOICE = "bf_emma"
DEFAULT_KOKORO_LANG = "en-gb"

PROMPTS: dict[str, str] = {
    "whatsapp_not_linked": (
        "WhatsApp is not linked yet. Please open whatsapp dash phone dot local on your mobile phone."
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
    "emergency_not_supported": (
        "Emergency numbers cannot be called on this WhatsApp phone. "
        "Please hang up and use a mobile phone or standard landline."
    ),
    "ready": "WhatsApp Phone is connected and ready.",
    "connecting": "Connecting.",
    "answering_video_call": "Answering video call.",
}

# Error prompts use a softer, apologetic ("sad") tone; informational prompts
# and IP-address digit clips use a clear, calm ("neutral") tone.
PROMPT_TONES: dict[str, str] = {
    "whatsapp_not_linked": "sad",
    "number_not_on_whatsapp": "sad",
    "no_internet": "sad",
    "call_failed": "sad",
    "invalid_number": "sad",
    "emergency_not_supported": "sad",
    "wifi_setup_started": "neutral",
    "ready": "neutral",
    "connecting": "neutral",
    "answering_video_call": "neutral",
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

_KOKORO_CACHE: dict[tuple[str, str], Any] = {}


def _find_kokoro_files(
    model_path: Path | None = None,
    voices_path: Path | None = None,
) -> tuple[Path, Path] | None:
    """Locate kokoro-v1.0.onnx and voices-v1.0.bin if present on disk."""
    if model_path and voices_path and model_path.is_file() and voices_path.is_file():
        return model_path, voices_path

    env_model = os.environ.get("KOKORO_MODEL_PATH")
    env_voices = os.environ.get("KOKORO_VOICES_PATH")
    if env_model and env_voices:
        mp, vp = Path(env_model), Path(env_voices)
        if mp.is_file() and vp.is_file():
            return mp, vp

    search_dirs = [
        Path.home() / ".cache" / "kokoro-onnx",
        Path.cwd(),
    ]
    for directory in search_dirs:
        mp = model_path or (directory / "kokoro-v1.0.onnx")
        vp = voices_path or (directory / "voices-v1.0.bin")
        if mp.is_file() and vp.is_file():
            return mp, vp
    return None


def _get_kokoro_engine(model_path: Path, voices_path: Path) -> Any:
    key = (str(model_path.resolve()), str(voices_path.resolve()))
    engine = _KOKORO_CACHE.get(key)
    if engine is None:
        from kokoro_onnx import Kokoro  # type: ignore[import]

        engine = Kokoro(str(model_path), str(voices_path))
        _KOKORO_CACHE[key] = engine
    return engine


def _build_kokoro_style(engine: Any, voice: str, tone: str) -> Any:
    """Return Kokoro voice style tensor for the requested voice and tone.

    In Kokoro-82M (StyleTTS 2 architecture), each voice embedding has shape
    ``(510, 1, 256)`` where ``[..., :128]`` governs speaker timbre and
    ``[..., 128:]`` governs prosody/delivery. For ``tone="sad"``, we keep the
    primary voice's timbre dominant while blending its prosody half toward
    softer, gentler style embeddings so error prompts sound warm and
    apologetic without altering the speaker's identity.
    """
    if tone != "sad":
        return voice

    base = engine.get_voice_style(voice).copy()
    voices = set(engine.get_voices())
    if "af_nicole" in voices and "bf_isabella" in voices:
        nicole = engine.get_voice_style("af_nicole")
        isabella = engine.get_voice_style("bf_isabella")
        base[..., 128:] = (
            0.50 * base[..., 128:]
            + 0.35 * nicole[..., 128:]
            + 0.15 * isabella[..., 128:]
        )
        base[..., :128] = 0.85 * base[..., :128] + 0.15 * nicole[..., :128]
    return base


def _format_sad_text(text: str) -> str:
    """Add subtle apologetic phrasing pauses for Kokoro's punctuation-driven prosody."""
    if text.startswith("Sorry, "):
        return "Sorry... " + text[len("Sorry, ") :]
    return text


def _postprocess_for_telephony(
    samples: Any,
    sample_rate: int,
    *,
    tone: str = "neutral",
    is_digit: bool = False,
) -> bytes:
    """Resample to 16 kHz mono 16-bit PCM with clean trimming and loudness normalization."""
    import math
    import numpy as np

    audio = np.asarray(samples, dtype=np.float64).reshape(-1)
    if audio.size == 0:
        return b""

    # Remove DC offset
    audio = audio - float(np.mean(audio))

    # Resample to 16 kHz cleanly
    if sample_rate != TARGET_SAMPLE_RATE:
        try:
            from scipy.signal import resample_poly  # type: ignore[import]

            g = math.gcd(TARGET_SAMPLE_RATE, sample_rate)
            audio = resample_poly(audio, TARGET_SAMPLE_RATE // g, sample_rate // g)
        except ImportError:
            n_out = int(round(audio.size * TARGET_SAMPLE_RATE / sample_rate))
            x_old = np.linspace(0.0, 1.0, audio.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
            audio = np.interp(x_new, x_old, audio)

    # First-order 80 Hz high-pass filter to clear sub-bass rumble before G.711 companding
    rc = 1.0 / (2.0 * math.pi * 80.0)
    dt = 1.0 / TARGET_SAMPLE_RATE
    alpha = rc / (rc + dt)
    hp = np.empty_like(audio)
    hp[0] = audio[0]
    for i in range(1, audio.size):
        hp[i] = alpha * (hp[i - 1] + audio[i] - audio[i - 1])
    audio = hp

    # Trim dead silence while keeping generous lead-in/lead-out margins so consonants never clip
    peak = float(np.max(np.abs(audio)))
    if peak > 0.0:
        nz = np.where(np.abs(audio) > 0.005 * peak)[0]
        if nz.size > 0:
            lead_keep = int(0.035 * TARGET_SAMPLE_RATE)
            tail_keep = int(0.060 * TARGET_SAMPLE_RATE)
            start = max(0, int(nz[0]) - lead_keep)
            end = min(audio.size, int(nz[-1]) + tail_keep)
            audio = audio[start:end]

    # Normalize RMS loudness (slightly softer for sad error prompts, crisp for neutral/digits)
    active = audio[np.abs(audio) > 0.01 * max(float(np.max(np.abs(audio))), 1e-9)]
    rms = float(np.sqrt(np.mean(active * active))) if active.size > 0 else 0.0
    target_db = -19.5 if tone == "sad" else -18.0
    target_rms = 10.0 ** (target_db / 20.0)
    if rms > 1e-6:
        audio = audio * (target_rms / rms)

    # Soft peak ceiling (-1.5 dBFS) so G.711 never clips
    max_amp = 0.84
    peak = float(np.max(np.abs(audio)))
    if peak > max_amp:
        audio = audio * (max_amp / peak)

    # Add clean silence padding + 5 ms micro-fades to avoid PipeWire/RTP start-stop clicks
    fade_len = min(int(0.005 * TARGET_SAMPLE_RATE), audio.size // 4)
    if fade_len > 1:
        ramp = np.linspace(0.0, 1.0, fade_len)
        audio[:fade_len] *= ramp
        audio[-fade_len:] *= ramp[::-1]

    pad_pre = np.zeros(int((0.040 if is_digit else 0.070) * TARGET_SAMPLE_RATE), dtype=np.float64)
    pad_post = np.zeros(int((0.100 if is_digit else 0.160) * TARGET_SAMPLE_RATE), dtype=np.float64)
    audio = np.concatenate([pad_pre, audio, pad_post])

    pcm = np.clip(np.round(audio * 32767.0), -32768, 32767).astype("<i2")
    return bytes(pcm.tobytes())


def _wav_has_audio(path: Path, *, strict: bool = False) -> bool:
    """Return True if `path` is non-empty and not a zero-frame WAV header."""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getnframes() > 0
    except wave.Error:
        return not strict
    except OSError:
        return False


def _write_pcm16_wav(out_path: Path, pcm_bytes: bytes, sample_rate: int = TARGET_SAMPLE_RATE) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)


def _extract_carrier_word(samples: Any, sample_rate: int) -> Any:
    """Slice the trailing digit word cleanly after the carrier sentence pause."""
    import numpy as np

    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    hop = max(1, int(0.004 * sample_rate))
    win = max(1, int(0.030 * sample_rate))
    if audio.size <= win:
        return audio

    # "The phone is ready now." ends cleanly between 1.10s and 1.48s at speed 0.95
    n_frames = (audio.size - win) // hop
    lo = min(max(0, int(1.10 * sample_rate / hop)), max(0, n_frames - 1))
    hi = min(max(lo + 1, int(1.48 * sample_rate / hop)), n_frames)
    rms = np.array(
        [
            float(np.sqrt(np.mean(audio[i * hop : i * hop + win] ** 2)))
            for i in range(lo, hi)
        ],
        dtype=np.float64,
    )
    if rms.size == 0:
        return audio
    cut = (lo + int(np.argmin(rms))) * hop + win // 2
    return audio[cut:]


def _synthesize_kokoro(
    text: str,
    out_path: Path,
    *,
    tone: str = "neutral",
    is_digit: bool = False,
    voice: str = DEFAULT_KOKORO_VOICE,
    lang: str = DEFAULT_KOKORO_LANG,
    model_path: Path | None = None,
    voices_path: Path | None = None,
) -> None:
    found = _find_kokoro_files(model_path, voices_path)
    if found is None:
        raise RuntimeError(
            "Kokoro model files (kokoro-v1.0.onnx and voices-v1.0.bin) not found. "
            "Pass --kokoro-model/--kokoro-voices or place them in ~/.cache/kokoro-onnx/."
        )
    engine = _get_kokoro_engine(*found)
    style = _build_kokoro_style(engine, voice, tone)

    is_short_single_word = is_digit or len(text.strip().rstrip(".!?").split()) == 1
    if is_short_single_word:
        # Synthesize single-word clips after a full carrier sentence so Kokoro's
        # encoder never hits its short-utterance frame-0 onset artifact.
        word = text.strip().rstrip(".!?")
        samples, sr = engine.create(
            f"The phone is ready now. {word.capitalize()}.",
            voice=style,
            speed=0.95,
            lang=lang,
            trim=True,
        )
        samples = _extract_carrier_word(samples, sr)
    else:
        spoken_text = _format_sad_text(text) if tone == "sad" else text
        if tone == "sad":
            speed = 0.90
            sentence_pause = 0.42
            clause_pause = 0.20
        else:
            speed = 1.00
            sentence_pause = 0.30
            clause_pause = 0.12

        samples, sr = engine.create(
            spoken_text,
            voice=style,
            speed=speed,
            lang=lang,
            trim=True,
            sentence_pause=sentence_pause,
            clause_pause=clause_pause,
        )

    pcm_bytes = _postprocess_for_telephony(samples, sr, tone=tone, is_digit=is_digit)
    _write_pcm16_wav(out_path, pcm_bytes, TARGET_SAMPLE_RATE)


def synthesize_wav(
    text: str,
    out_path: Path,
    *,
    tone: str = "neutral",
    is_digit: bool = False,
    backend: str = "auto",
    voice: str = DEFAULT_KOKORO_VOICE,
    lang: str = DEFAULT_KOKORO_LANG,
    kokoro_model: Path | None = None,
    kokoro_voices: Path | None = None,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)

    use_kokoro = backend == "kokoro"
    if backend == "auto" and _find_kokoro_files(kokoro_model, kokoro_voices) is not None:
        try:
            import kokoro_onnx  # noqa: F401  # type: ignore[import]

            use_kokoro = True
        except ImportError:
            use_kokoro = False

    if use_kokoro:
        _synthesize_kokoro(
            text,
            out_path,
            tone=tone,
            is_digit=is_digit,
            voice=voice,
            lang=lang,
            model_path=kokoro_model,
            voices_path=kokoro_voices,
        )
        return

    if backend in ("auto", "say") and shutil.which("say") and shutil.which("afconvert"):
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
            if not _wav_has_audio(out_path, strict=True):
                out_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"macOS 'say' produced empty audio for {out_path.name} "
                    "(SpeechSynthesis daemon unavailable)"
                )
        finally:
            aiff_path.unlink(missing_ok=True)
    elif backend in ("auto", "espeak") and shutil.which("espeak-ng"):
        subprocess.run(
            ["espeak-ng", "-v", "en-gb", "-s", "145", "-w", str(out_path), text],
            check=True,
        )
    else:
        raise RuntimeError(
            "Need either 'kokoro-onnx' (+ model files), macOS 'say'+'afconvert', or Linux 'espeak-ng'"
        )


def _invoke_synthesize(
    text: str,
    out_path: Path,
    *,
    tone: str,
    is_digit: bool,
    backend: str,
    voice: str,
    lang: str,
    kokoro_model: Path | None,
    kokoro_voices: Path | None,
) -> None:
    """Invoke `synthesize_wav`, staying compatible with 2-arg test stubs."""
    params = inspect.signature(synthesize_wav).parameters
    if "tone" in params:
        synthesize_wav(
            text,
            out_path,
            tone=tone,
            is_digit=is_digit,
            backend=backend,
            voice=voice,
            lang=lang,
            kokoro_model=kokoro_model,
            kokoro_voices=kokoro_voices,
        )
    else:
        synthesize_wav(text, out_path)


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


def generate_all_prompts(
    root: Path,
    *,
    force: bool = False,
    backend: str = "auto",
    voice: str = DEFAULT_KOKORO_VOICE,
    lang: str = DEFAULT_KOKORO_LANG,
    kokoro_model: Path | None = None,
    kokoro_voices: Path | None = None,
) -> tuple[int, int]:
    """Generate missing or changed WAV prompts under `root`.

    Returns ``(generated_count, skipped_count)``.
    """
    manifest_path = root / MANIFEST_FILENAME
    previous = {} if force else _load_manifest(manifest_path)

    expected: dict[str, tuple[str, str, bool]] = {}
    for name, text in PROMPTS.items():
        tone = PROMPT_TONES.get(name, "neutral")
        expected[f"{name}.wav"] = (text, tone, False)
    for name, text in DIGITS.items():
        expected[f"digits/{name}.wav"] = (text, "neutral", True)

    generated = 0
    skipped = 0
    updated_manifest: dict[str, str] = {}

    for rel_path, (text, tone, is_digit) in expected.items():
        out_path = root / rel_path
        if (
            not force
            and previous.get(rel_path) == text
            and _wav_has_audio(out_path)
        ):
            skipped += 1
        else:
            _invoke_synthesize(
                text,
                out_path,
                tone=tone,
                is_digit=is_digit,
                backend=backend,
                voice=voice,
                lang=lang,
                kokoro_model=kokoro_model,
                kokoro_voices=kokoro_voices,
            )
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
    parser.add_argument(
        "--backend",
        choices=("auto", "kokoro", "say", "espeak"),
        default="auto",
        help="TTS backend to use (default: auto).",
    )
    parser.add_argument(
        "--voice",
        default=DEFAULT_KOKORO_VOICE,
        help=f"Kokoro voice preset (default: {DEFAULT_KOKORO_VOICE}).",
    )
    parser.add_argument(
        "--lang",
        default=DEFAULT_KOKORO_LANG,
        help=f"Kokoro phonemizer language (default: {DEFAULT_KOKORO_LANG}).",
    )
    parser.add_argument(
        "--kokoro-model",
        type=Path,
        default=None,
        help="Path to kokoro-v1.0.onnx model file.",
    )
    parser.add_argument(
        "--kokoro-voices",
        type=Path,
        default=None,
        help="Path to voices-v1.0.bin voicepack file.",
    )
    args = parser.parse_args(argv)

    root = args.output_dir or (Path(__file__).resolve().parents[1] / "assets" / "prompts")
    generated, skipped = generate_all_prompts(
        root,
        force=args.force,
        backend=args.backend,
        voice=args.voice,
        lang=args.lang,
        kokoro_model=args.kokoro_model,
        kokoro_voices=args.kokoro_voices,
    )
    if generated == 0:
        print(f"All {skipped} WAV prompts already up to date in {root}")
    else:
        print(f"Generated {generated} WAV prompt(s) ({skipped} already up to date) in {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

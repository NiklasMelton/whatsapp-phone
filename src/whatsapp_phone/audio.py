"""Audio prompt playback and PipeWire volume/gain control.

Provides both PipeWirePromptPlayer (production Raspberry Pi 4) and
MockPromptPlayer (macOS/Linux CI).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from whatsapp_phone.config import AudioConfig
from whatsapp_phone.paths import resolve_release_root

logger = logging.getLogger(__name__)


class VoicePrompt(StrEnum):
    WHATSAPP_NOT_LINKED = "whatsapp_not_linked"
    NUMBER_NOT_ON_WHATSAPP = "number_not_on_whatsapp"
    NO_INTERNET = "no_internet"
    CALL_FAILED = "call_failed"
    WIFI_SETUP_STARTED = "wifi_setup_started"
    INVALID_NUMBER = "invalid_number"
    EMERGENCY_NOT_SUPPORTED = "emergency_not_supported"
    READY = "ready"
    CONNECTING = "connecting"
    ANSWERING_VIDEO_CALL = "answering_video_call"


PROMPT_FALLBACK_TEXT: dict[VoicePrompt, str] = {
    VoicePrompt.WHATSAPP_NOT_LINKED: (
        "WhatsApp is not linked yet. Please open whatsapp dash phone dot local on your phone."
    ),
    VoicePrompt.NUMBER_NOT_ON_WHATSAPP: (
        "Sorry, that phone number is not registered on WhatsApp."
    ),
    VoicePrompt.NO_INTERNET: (
        "There is no internet connection. Dial star star 9 9 9 hash to set up Wi-Fi."
    ),
    VoicePrompt.CALL_FAILED: "Sorry, the WhatsApp call could not be placed. Please try again.",
    VoicePrompt.WIFI_SETUP_STARTED: (
        "Wi-Fi setup mode started. Connect your phone to WhatsApp Phone Setup Wi-Fi."
    ),
    VoicePrompt.INVALID_NUMBER: "That number could not be dialed. Please check and try again.",
    VoicePrompt.EMERGENCY_NOT_SUPPORTED: (
        "Emergency numbers cannot be dialed on this WhatsApp phone. "
        "Please hang up and use a mobile phone or standard landline."
    ),
    VoicePrompt.READY: "WhatsApp Phone is ready.",
    VoicePrompt.CONNECTING: "Connecting.",
    VoicePrompt.ANSWERING_VIDEO_CALL: "Answering video call.",
}


@dataclass(frozen=True, slots=True)
class StatusAnnouncement:
    wifi_connected: bool
    ip_address: str | None
    whatsapp_linked: bool
    handset_connected: bool


class PromptPlayer(Protocol):
    async def play_prompt(self, prompt: VoicePrompt) -> None:
        """Play a pre-recorded offline prompt into the handset speaker."""
        ...

    async def speak_status(self, status: StatusAnnouncement) -> None:
        """Speak current connectivity status and IP address into the handset (*0#)."""
        ...

    async def set_speaker_volume(self, level: float) -> None:
        """Set PipeWire handset speaker volume (0.0 .. 1.5)."""
        ...

    async def set_mic_gain(self, level: float) -> None:
        """Set PipeWire handset microphone gain (0.0 .. 1.5)."""
        ...

    async def cancel_playback(self) -> None:
        """Abort any in-progress prompt playback (e.g., on handset hangup)."""
        ...


class PipeWirePromptPlayer:
    """Plays offline WAV prompts and adjusts PipeWire virtual handset gain."""

    def __init__(
        self,
        audio_config: AudioConfig,
        *,
        prompts_dir: Path | None = None,
    ) -> None:
        self.audio_config = audio_config
        self.prompts_dir = prompts_dir or (
            resolve_release_root(__file__) / "assets" / "prompts"
        )
        self._active_proc: asyncio.subprocess.Process | None = None
        self._cancelled: bool = False

    async def cancel_playback(self) -> None:
        self._cancelled = True
        proc = self._active_proc
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()

    async def play_prompt(self, prompt: VoicePrompt) -> None:
        self._cancelled = False
        wav_path = self.prompts_dir / f"{prompt.value}.wav"
        if wav_path.is_file():
            await self._play_wav(wav_path)
            return
        text = PROMPT_FALLBACK_TEXT.get(prompt, prompt.value.replace("_", " "))
        await self._speak_fallback_tts(text)

    async def speak_status(self, status: StatusAnnouncement) -> None:
        self._cancelled = False
        # Build sequence of WAV clips if available; fall back to offline espeak-ng
        if not status.wifi_connected:
            await self.play_prompt(VoicePrompt.NO_INTERNET)
            return

        if status.whatsapp_linked:
            await self.play_prompt(VoicePrompt.READY)
        else:
            await self.play_prompt(VoicePrompt.WHATSAPP_NOT_LINKED)

        if self._cancelled:
            return

        if status.ip_address:
            digits_dir = self.prompts_dir / "digits"
            if digits_dir.is_dir():
                for ch in status.ip_address:
                    if self._cancelled:
                        return
                    clip = digits_dir / ("dot.wav" if ch == "." else f"{ch}.wav")
                    if clip.is_file():
                        await self._play_wav(clip)
            else:
                spoken_ip = " ".join("dot" if c == "." else c for c in status.ip_address)
                await self._speak_fallback_tts(f"I P address is {spoken_ip}")

    async def set_speaker_volume(self, level: float) -> None:
        pct = int(round(max(0.0, min(1.5, level)) * 100))
        await self._run_pactl("set-sink-volume", self.audio_config.virtual_sink, f"{pct}%")

    async def set_mic_gain(self, level: float) -> None:
        pct = int(round(max(0.0, min(1.5, level)) * 100))
        await self._run_pactl("set-source-volume", self.audio_config.virtual_source, f"{pct}%")

    async def _play_wav(self, wav_path: Path) -> None:
        if shutil.which("paplay"):
            cmd = ["paplay", "-d", self.audio_config.virtual_sink, str(wav_path)]
        elif shutil.which("pw-play"):
            cmd = ["pw-play", "--target", self.audio_config.virtual_sink, str(wav_path)]
        else:
            logger.warning("Neither paplay nor pw-play installed; cannot play %s", wav_path)
            return
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_proc = proc
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        except asyncio.CancelledError:
            self._cancelled = True
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            raise
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("Audio playback timed out for %s", wav_path)
            return
        finally:
            if self._active_proc is proc:
                self._active_proc = None
        if proc.returncode != 0 and not self._cancelled:
            logger.warning(
                "Audio playback failed (%s): %s",
                proc.returncode,
                stderr.decode("utf-8", errors="ignore").strip(),
            )

    async def _speak_fallback_tts(self, text: str) -> None:
        if not shutil.which("espeak-ng") or not shutil.which("paplay"):
            logger.info("Prompt (silent fallback): %s", text)
            return
        # Pipe espeak-ng WAV stdout into paplay targeting the handset virtual sink
        espeak = await asyncio.create_subprocess_exec(
            "espeak-ng",
            "-v",
            "en-gb",
            "-s",
            "145",
            "--stdout",
            text,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            wav_bytes, _ = await asyncio.wait_for(espeak.communicate(), timeout=15.0)
        except asyncio.CancelledError:
            self._cancelled = True
            if espeak.returncode is None:
                espeak.kill()
                await espeak.wait()
            raise
        except TimeoutError:
            espeak.kill()
            await espeak.wait()
            return
        if not wav_bytes or self._cancelled:
            return
        player = await asyncio.create_subprocess_exec(
            "paplay",
            "-d",
            self.audio_config.virtual_sink,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._active_proc = player
        try:
            await asyncio.wait_for(player.communicate(input=wav_bytes), timeout=30.0)
        except asyncio.CancelledError:
            self._cancelled = True
            if player.returncode is None:
                player.terminate()
                try:
                    await asyncio.wait_for(player.wait(), timeout=1.0)
                except TimeoutError:
                    player.kill()
                    await player.wait()
            raise
        except TimeoutError:
            player.kill()
            await player.wait()
        finally:
            if self._active_proc is player:
                self._active_proc = None

    async def _run_pactl(self, *args: str) -> None:
        if not shutil.which("pactl"):
            return
        proc = await asyncio.create_subprocess_exec(
            "pactl",
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()


class MockPromptPlayer:
    """In-memory PromptPlayer for deterministic unit and integration testing."""

    def __init__(self) -> None:
        self.played_prompts: list[VoicePrompt] = []
        self.spoken_statuses: list[StatusAnnouncement] = []
        self.speaker_volume: float = 0.85
        self.mic_gain: float = 0.85

    async def play_prompt(self, prompt: VoicePrompt) -> None:
        self.played_prompts.append(prompt)

    async def speak_status(self, status: StatusAnnouncement) -> None:
        self.spoken_statuses.append(status)

    async def set_speaker_volume(self, level: float) -> None:
        self.speaker_volume = max(0.0, min(1.5, level))

    async def set_mic_gain(self, level: float) -> None:
        self.mic_gain = max(0.0, min(1.5, level))

    async def cancel_playback(self) -> None:
        self.cancel_count = getattr(self, "cancel_count", 0) + 1

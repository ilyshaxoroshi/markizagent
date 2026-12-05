"""Microphone capture and speech-to-text for MarkizAgent.

The microphone is captured through sounddevice (which bundles PortAudio on
Windows) and transcribed with SpeechRecognition's free Google Web Speech
backend. Both packages are optional at runtime so the rest of the app keeps
working if a build was produced without them.
"""

from __future__ import annotations

import array
import ctypes
import math
import os
import time
from typing import Any

SAMPLE_RATE = 16_000
BLOCK = 800  # 50 ms at 16 kHz
CHANNELS = 1
SAMPLE_WIDTH = 2
SILENCE_AFTER_SPEECH = 0.9
DEFAULT_INITIAL_TIMEOUT = 7.0
DEFAULT_PHRASE_LIMIT = 20.0
DEFAULT_THRESHOLD = 260.0


class VoiceError(RuntimeError):
    """A user-facing voice input failure."""


def speech_language() -> str:
    """Return the speech language, e.g. ``ru-RU``.

    ``MARKIZ_SPEECH_LANG`` wins. Otherwise use the Windows UI language, which
    is what a normal user expects when they press the voice key.
    """
    explicit = (os.environ.get("MARKIZ_SPEECH_LANG") or "").strip()
    if explicit:
        return explicit
    if os.name == "nt":
        try:
            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            import locale

            code = locale.windows_locale.get(lcid)
            if code:
                return code.replace("_", "-")
        except Exception:
            pass
    try:
        import locale

        code = locale.getlocale()[0]
        if code:
            return code.replace("_", "-")
    except Exception:
        pass
    return "en-US"


def _rms(data: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(data)
    if not samples:
        return 0.0
    return math.sqrt(sum(value * value for value in samples) / len(samples))


def _seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return value if value > 0 else default


def record_microphone(
    initial_timeout: float | None = None,
    phrase_limit: float | None = None,
) -> bytes:
    """Record one utterance and return raw 16 kHz mono int16 PCM.

    Recording starts when the microphone level crosses a small threshold and
    stops after a short silence, so the user does not have to press a second
    hotkey. Raises :class:`VoiceError` when no microphone/speech is available.
    """
    try:
        import sounddevice as sd
    except Exception as exc:  # pragma: no cover - optional build dependency
        raise VoiceError(
            "Voice input needs the sounddevice package. Reinstall MarkizAgent."
        ) from exc

    wait = initial_timeout or _seconds("MARKIZ_SPEECH_TIMEOUT", DEFAULT_INITIAL_TIMEOUT)
    limit = phrase_limit or _seconds("MARKIZ_SPEECH_LIMIT", DEFAULT_PHRASE_LIMIT)
    threshold = _seconds("MARKIZ_SPEECH_THRESHOLD", DEFAULT_THRESHOLD)

    frames: list[bytes] = []
    pre_roll: list[bytes] = []
    started = False
    started_at = time.monotonic()
    speech_at = 0.0
    last_voice = 0.0

    try:
        with sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=BLOCK,
        ) as stream:
            while True:
                data, _overflowed = stream.read(BLOCK)
                raw = bytes(data)
                now = time.monotonic()
                level = _rms(raw)

                if not started:
                    pre_roll.append(raw)
                    if len(pre_roll) > 5:
                        pre_roll.pop(0)
                    if level >= threshold:
                        started = True
                        speech_at = now
                        last_voice = now
                        frames.extend(pre_roll)
                        pre_roll.clear()
                    elif now - started_at >= wait:
                        raise VoiceError("No speech detected.")
                else:
                    frames.append(raw)
                    if level >= threshold:
                        last_voice = now
                    if now - last_voice >= SILENCE_AFTER_SPEECH:
                        break
                    if now - speech_at >= limit:
                        break
    except VoiceError:
        raise
    except Exception as exc:
        raise VoiceError(f"Microphone unavailable: {exc}") from exc

    audio = b"".join(frames)
    if len(audio) < SAMPLE_RATE * SAMPLE_WIDTH * 0.15:
        raise VoiceError("No speech detected.")
    return audio


def transcribe_audio(audio: bytes, language: str | None = None) -> str:
    """Transcribe raw PCM with the free Google Web Speech endpoint."""
    try:
        import speech_recognition as sr
    except Exception as exc:  # pragma: no cover - optional build dependency
        raise VoiceError(
            "Voice input needs the SpeechRecognition package. Reinstall MarkizAgent."
        ) from exc

    recognizer = sr.Recognizer()
    payload: Any = sr.AudioData(audio, SAMPLE_RATE, SAMPLE_WIDTH)
    try:
        text = recognizer.recognize_google(payload, language=language or speech_language())
    except sr.UnknownValueError as exc:
        raise VoiceError("Could not understand the speech.") from exc
    except sr.RequestError as exc:
        raise VoiceError(f"Speech service unavailable: {exc}") from exc
    except Exception as exc:
        raise VoiceError(f"Speech recognition failed: {exc}") from exc

    text = " ".join(str(text or "").split()).strip()
    if not text:
        raise VoiceError("No speech detected.")
    return text

"""Microphone capture and speech-to-text for MarkizAgent.

Real-time dictation uses Vosk: the audio never leaves the machine and partial
words appear in the prompt while the user speaks. The small Russian/English
model is downloaded once into ``~/.markizagent/models``. Other languages fall
back to SpeechRecognition's Google Web Speech backend, which is not streaming.
"""

from __future__ import annotations

import array
import ctypes
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave
import zipfile
from pathlib import Path
from typing import Any, Callable

SAMPLE_RATE = 16_000
BLOCK = 800  # 50 ms at 16 kHz
CHANNELS = 1
SAMPLE_WIDTH = 2
SILENCE_AFTER_SPEECH = 0.9
DEFAULT_INITIAL_TIMEOUT = 7.0
DEFAULT_PHRASE_LIMIT = 20.0
DEFAULT_THRESHOLD = 260.0
MODELS_DIR = Path.home() / ".markizagent" / "models"

MODEL_SPECS: dict[str, tuple[str, str]] = {
    "ru": (
        "vosk-model-small-ru-0.22",
        "https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip",
    ),
    "en": (
        "vosk-model-small-en-us-0.15",
        "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip",
    ),
}


class VoiceError(RuntimeError):
    """A user-facing voice input failure."""


def is_termux() -> bool:
    """Whether we are running inside Android's Termux environment."""
    prefix = os.environ.get("PREFIX") or ""
    return bool(
        os.environ.get("TERMUX_VERSION")
        or "com.termux" in prefix
        or shutil.which("termux-microphone-record")
    )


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
    for env_name in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = (os.environ.get(env_name) or "").split(".")[0].split("@")[0].strip()
        if value and value not in {"C", "POSIX"}:
            return value.replace("_", "-")
    try:
        import locale

        code = locale.getlocale()[0]
        if code:
            return code.replace("_", "-")
    except Exception:
        pass
    return "en-US"


def _language_key(language: str | None = None) -> str:
    value = (language or speech_language()).replace("_", "-")
    return value.split("-", 1)[0].lower()


def _model_target(language: str | None = None) -> Path | None:
    override = (os.environ.get("MARKIZ_SPEECH_MODEL_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    spec = MODEL_SPECS.get(_language_key(language))
    if spec is None:
        return None
    return MODELS_DIR / spec[0]


def supports_streaming(language: str | None = None) -> bool:
    """Whether a local Vosk model is known for this language."""
    return _model_target(language) is not None


def model_ready(language: str | None = None) -> bool:
    target = _model_target(language)
    return bool(target and target.is_dir())


def ensure_model(language: str | None = None) -> Path:
    """Return the local Vosk model, downloading it once if necessary."""
    target = _model_target(language)
    key = _language_key(language)
    if target is None:
        raise VoiceError(f"No streaming speech model for {language or key}.")
    if target.is_dir():
        return target
    spec = MODEL_SPECS.get(key)
    if spec is None:
        raise VoiceError(f"No streaming speech model for {language or key}.")

    name, url = spec
    target.parent.mkdir(parents=True, exist_ok=True)
    archive = target.parent / f"{name}.zip"
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "markizagent"}
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            with archive.open("wb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(target.parent)
    except Exception as exc:
        shutil.rmtree(target, ignore_errors=True)
        raise VoiceError(f"Could not download the speech model: {exc}") from exc
    finally:
        try:
            archive.unlink()
        except OSError:
            pass
    if not target.is_dir():
        raise VoiceError("The speech model archive was incomplete.")
    return target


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


def _emit(callback: Callable[[str], None] | None, text: str) -> None:
    if callback is None:
        return
    try:
        callback(text)
    except Exception:
        pass


def stream_microphone(
    language: str | None = None,
    on_partial: Callable[[str], None] | None = None,
    on_final: Callable[[str], None] | None = None,
    stop_event: threading.Event | None = None,
) -> str:
    """Record and transcribe in real time with Vosk.

    ``on_partial`` receives the current uncommitted text; ``on_final`` receives
    completed phrases. Returns the full committed transcript.
    """
    try:
        import sounddevice as sd
    except Exception as exc:  # pragma: no cover - optional build dependency
        raise VoiceError(
            "Voice input needs the sounddevice package. Reinstall MarkizAgent."
        ) from exc
    try:
        from vosk import KaldiRecognizer, Model, SetLogLevel
    except Exception as exc:  # pragma: no cover - optional build dependency
        raise VoiceError(
            "Voice input needs the vosk package. Reinstall MarkizAgent."
        ) from exc

    language = language or speech_language()
    model_path = ensure_model(language)
    SetLogLevel(-1)
    try:
        model = Model(str(model_path))
        recognizer = KaldiRecognizer(model, SAMPLE_RATE)
    except Exception as exc:
        raise VoiceError(f"Speech model failed to load: {exc}") from exc

    wait = _seconds("MARKIZ_SPEECH_TIMEOUT", DEFAULT_INITIAL_TIMEOUT)
    limit = _seconds("MARKIZ_SPEECH_LIMIT", DEFAULT_PHRASE_LIMIT)
    threshold = _seconds("MARKIZ_SPEECH_THRESHOLD", DEFAULT_THRESHOLD)
    stop = stop_event or threading.Event()

    pre_roll: list[bytes] = []
    committed: list[str] = []
    last_partial = ""
    started = False
    started_at = time.monotonic()
    speech_at = 0.0
    last_voice = 0.0

    def feed(chunk: bytes) -> None:
        nonlocal last_partial
        if recognizer.AcceptWaveform(chunk):
            text = str(json.loads(recognizer.Result()).get("text") or "").strip()
            if text:
                committed.append(text)
                _emit(on_final, text)
            last_partial = ""
            _emit(on_partial, "")
        else:
            text = str(json.loads(recognizer.PartialResult()).get("partial") or "").strip()
            if text and text != last_partial:
                last_partial = text
                _emit(on_partial, text)

    try:
        with sd.RawInputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=BLOCK,
        ) as stream:
            while not stop.is_set():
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
                        for chunk in pre_roll:
                            feed(chunk)
                        pre_roll.clear()
                    elif now - started_at >= wait:
                        break
                    continue

                feed(raw)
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

    if not started:
        _emit(on_partial, "")
        raise VoiceError("No speech detected.")

    try:
        text = str(json.loads(recognizer.FinalResult()).get("text") or "").strip()
        if text:
            committed.append(text)
            _emit(on_final, text)
    except Exception:
        pass
    _emit(on_partial, "")

    result = " ".join(committed).strip()
    if not result:
        raise VoiceError("No speech detected.")
    return result


def record_microphone(
    initial_timeout: float | None = None,
    phrase_limit: float | None = None,
    stop_event: threading.Event | None = None,
) -> bytes:
    """Record one utterance and return raw 16 kHz mono int16 PCM.

    Used as a fallback for languages without a local Vosk model.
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
    stop = stop_event or threading.Event()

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
            while not stop.is_set():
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


def _pcm16_mono_16k(raw: bytes, channels: int, rate: int, width: int) -> bytes:
    """Convert 16-bit PCM to mono 16 kHz (naive linear resampling)."""
    if width != 2:
        raise VoiceError("Microphone returned audio in an unsupported format.")
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if channels > 1:
        mono = array.array(
            "h",
            (
                int(sum(samples[i : i + channels]) / channels)
                for i in range(0, len(samples) - channels + 1, channels)
            ),
        )
        samples = mono
    if rate == SAMPLE_RATE or len(samples) < 2:
        return samples.tobytes()
    out_len = max(1, int(round(len(samples) * SAMPLE_RATE / rate)))
    converted = array.array("h", bytes(2 * out_len))
    for i in range(out_len):
        src = i * rate / SAMPLE_RATE
        lo = int(src)
        hi = min(lo + 1, len(samples) - 1)
        frac = src - lo
        converted[i] = int(samples[lo] * (1.0 - frac) + samples[hi] * frac)
    return converted.tobytes()


def record_termux(
    stop_event: threading.Event | None = None,
    seconds: float | None = None,
) -> bytes:
    """Record with Termux:API (``termux-microphone-record``) and return PCM.

    Android has no PortAudio/Vosk in the Termux Python environment, so this is
    the batch fallback: record up to ``seconds``, then transcribe with Google.
    Requires the Termux:API Android app and the ``flac`` package for the
    SpeechRecognition encoder.
    """
    command = shutil.which("termux-microphone-record")
    if not command:
        raise VoiceError(
            "Termux voice needs the Termux:API app plus `pkg install termux-api flac`."
        )
    duration = int(seconds or _seconds("MARKIZ_SPEECH_LIMIT", DEFAULT_PHRASE_LIMIT))
    duration = max(1, min(duration, 120))
    stop = stop_event or threading.Event()

    handle, name = tempfile.mkstemp(suffix=".wav", prefix="markiz-voice-")
    os.close(handle)
    path = Path(name)
    try:
        try:
            proc = subprocess.Popen(
                [command, "-f", str(path), "-l", str(duration)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise VoiceError(f"Could not start the Termux recorder: {exc}") from exc
        while proc.poll() is None:
            if stop.is_set():
                proc.terminate()
                break
            time.sleep(0.1)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if not path.is_file() or path.stat().st_size < 44:
            raise VoiceError(
                "Termux recorder produced no audio. Is the Termux:API app installed?"
            )
        try:
            with wave.open(str(path), "rb") as wav:
                frames = wav.readframes(wav.getnframes())
                channels, rate, width = (
                    wav.getnchannels(),
                    wav.getframerate(),
                    wav.getsampwidth(),
                )
        except (wave.Error, EOFError) as exc:
            raise VoiceError(f"Bad audio from the Termux recorder: {exc}") from exc
        if len(frames) < SAMPLE_RATE * SAMPLE_WIDTH * 0.15:
            raise VoiceError("No speech detected.")
        return _pcm16_mono_16k(frames, channels, rate, width)
    finally:
        try:
            path.unlink()
        except OSError:
            pass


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
        text = recognizer.recognize_google(
            payload, language=language or speech_language()
        )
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

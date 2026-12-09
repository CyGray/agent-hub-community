"""Groq Whisper speech-to-text adapter for Agent Hub."""

from __future__ import annotations

import base64
import json
import os
import random
import struct
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    requests = None  # type: ignore

import logging
import time

logger = logging.getLogger("groq_adapter")

CONFIG_DIR = Path.home() / ".config" / "agent-hub"
KEY_FILE = CONFIG_DIR / "groq_api_key"
DEFAULT_MODEL = "whisper-large-v3-turbo"
GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"

# 429 and 5xx responses are transient: Groq returns raw 500s in brief windows that clear on
# their own, so a segment is retried with a patient backoff before the Hub gives up on it.
# A single oversized upload cannot be fixed by retrying, so the client records in segments
# and keeps each request small; 400/401/413 therefore fail fast instead of being retried.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 6
MAX_BACKOFF = 16.0


class GroqTransientError(RuntimeError):
    """Groq was unreachable or degraded on every attempt; worth retrying later."""


def _retry_delay(attempt: int, response=None) -> float:
    """Jittered exponential backoff, honoring a Retry-After header when present."""
    header = None
    if response is not None:
        headers = getattr(response, "headers", None)
        if headers is not None:
            try:
                header = headers.get("Retry-After")
            except Exception:
                header = None
    if header:
        try:
            return max(0.0, min(MAX_BACKOFF, float(header)))
        except (TypeError, ValueError):
            pass
    return min(MAX_BACKOFF, 1.0 * (2 ** attempt)) * (0.85 + random.random() * 0.3)


def _raise_groq_error(status: Optional[int], message: str) -> None:
    """Map a Groq HTTP error status onto the exception the Hub surfaces."""
    if status == 401:
        raise ValueError(f"Invalid Groq API key: {message}")
    if status == 400:
        raise ValueError(f"Groq audio error: {message}")
    if status == 413:
        raise ValueError(f"Groq rejected the audio as too large: {message}")
    if status in RETRYABLE_STATUS:
        raise GroqTransientError(
            f"Groq is temporarily unavailable (HTTP {status}) after {MAX_ATTEMPTS} attempts: {message}"
        )
    raise RuntimeError(f"Groq transcription failed ({status}): {message}")

MIME_TO_EXT = {
    "audio/webm": "webm",
    "audio/webm;codecs=opus": "webm",
    "audio/mp4": "mp4",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/ogg": "ogg",
    "audio/ogg;codecs=opus": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
}

EXT_TO_MIME = {
    "webm": "audio/webm",
    "mp4": "audio/mp4",
    "m4a": "audio/m4a",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
}


def normalize_model(model: Optional[str] = None) -> str:
    """Normalize model names like whisper-v3-turbo to Groq's official model ID."""
    if not model:
        return DEFAULT_MODEL
    cleaned = model.strip().lower()
    if cleaned in {"whisper-v3-turbo", "whisper-turbo", "whisper-large-v3-turbo", "turbo"}:
        return "whisper-large-v3-turbo"
    if cleaned in {"whisper-v3", "whisper-large-v3", "large-v3"}:
        return "whisper-large-v3"
    return model.strip()


def get_api_key(explicit_key: Optional[str] = None) -> Optional[str]:
    """Resolve Groq API key from explicit argument, environment, or saved config."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    env_key = os.environ.get("GROQ_API_KEY", "").strip()
    if env_key:
        return env_key
    if KEY_FILE.is_file():
        try:
            saved = KEY_FILE.read_text(encoding="utf-8").strip()
            if saved:
                return saved
        except OSError:
            pass
    return None


def save_api_key(key: str) -> None:
    """Save Groq API key to user config directory."""
    cleaned = key.strip()
    if not cleaned:
        clear_api_key()
        return
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    KEY_FILE.write_text(cleaned, encoding="utf-8")
    KEY_FILE.chmod(0o600)


def clear_api_key() -> None:
    """Remove saved Groq API key from user config."""
    try:
        if KEY_FILE.exists():
            KEY_FILE.unlink()
    except OSError:
        pass


def extension_for_mime(mime_type: str) -> str:
    """Return an appropriate audio file extension for the given mime type."""
    normalized = mime_type.split(";")[0].strip().lower()
    return MIME_TO_EXT.get(normalized, "webm")


# --- WebM duration repair ----------------------------------------------------------------
# Android's MediaRecorder emits a timeline containing one enormous discontinuity: a 10 second
# recording has been observed carrying a single 976 second jump between two audio packets.
# Browsers derive the WebM Duration from the last packet's timecode, so the file declares
# 986 seconds of audio, and Groq answers a request whose declared duration is that large with
# a raw HTTP 500 before it decodes anything. The audio itself is untouched and perfect, so the
# failure looks exactly like "the recording is too long". The real length is recovered from the
# packet count and the typical inter-packet delta, and written back in place: the Duration
# element is a fixed width float, so every other offset in the file (SeekHead included) stays
# valid.

_WEBM_MIME_TYPES = {"audio/webm", "video/webm"}
_SEGMENT_ID = 0x18538067
_INFO_ID = 0x1549A966
_CLUSTER_ID = 0x1F43B675
_TIMECODE_ID = 0xE7
_SIMPLE_BLOCK_ID = 0xA3
_BLOCK_GROUP_ID = 0xA0
_BLOCK_ID = 0xA1
_TIMECODE_SCALE_ID = 0x2AD7B1
_DURATION_ID = 0x4489
_DEFAULT_TIMECODE_SCALE = 1_000_000  # nanoseconds per tick, i.e. milliseconds
# A declared duration this far past the real one is the Android discontinuity rather than a
# legitimate long recording, so honest values are left alone. Groq tolerates a generous spread
# either side of the real length and only rejects zero or very large values.
_DURATION_SLACK = 1.5
_DURATION_SLACK_MS = 5000.0


def _read_vint(data: bytes, pos: int) -> tuple[int, int]:
    """Read an EBML variable-length integer, returning (value, byte length)."""
    first = data[pos]
    length, mask = 1, 0x80
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(data):
        raise ValueError("truncated EBML integer")
    value = first & (mask - 1)
    for offset in range(1, length):
        value = (value << 8) | data[pos + offset]
    return value, length


def _element_id_length(data: bytes, pos: int) -> int:
    """EBML element ids are 1-4 bytes, the length marked by the first set bit."""
    first = data[pos]
    length, mask = 1, 0x80
    while length < 5 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 4:
        raise ValueError("invalid EBML element id")
    return length


def _children(data: bytes, start: int, end: int):
    """Yield (element_id, payload_offset, payload_size) for a master element's children."""
    pos = start
    while pos < end:
        id_length = _element_id_length(data, pos)
        element_id = int.from_bytes(data[pos:pos + id_length], "big")
        size, size_length = _read_vint(data, pos + id_length)
        payload = pos + id_length + size_length
        if payload + size > len(data):
            raise ValueError("EBML element overruns the buffer")
        yield element_id, payload, size
        pos = payload + size


def _block_timecode(data: bytes, payload: int) -> int:
    """Relative timecode of a Block/SimpleBlock: a track-number vint then a signed int16."""
    track_length = _element_id_length(data, payload)
    return int.from_bytes(data[payload + track_length:payload + track_length + 2], "big", signed=True)


def _declared_duration(data: bytes) -> tuple[int, int, float]:
    """Return (payload_offset, width, milliseconds) for the Info Duration element."""
    for element_id, payload, size in _children(data, 0, len(data)):
        if element_id != _SEGMENT_ID:
            continue
        for child_id, child_payload, child_size in _children(data, payload, payload + size):
            if child_id != _INFO_ID:
                continue
            for field_id, field_payload, field_size in _children(data, child_payload, child_payload + child_size):
                if field_id == _DURATION_ID and field_size in (4, 8):
                    raw = data[field_payload:field_payload + field_size]
                    return field_payload, field_size, struct.unpack(">f" if field_size == 4 else ">d", raw)[0]
    raise ValueError("no WebM Duration element")


def _block_timecodes_ms(data: bytes) -> list[float]:
    """Absolute timecode in milliseconds for every block in the stream."""
    segment = None
    for element_id, payload, size in _children(data, 0, len(data)):
        if element_id == _SEGMENT_ID:
            segment = (payload, payload + size)
            break
    if segment is None:
        raise ValueError("no WebM Segment element")

    scale, info, clusters = _DEFAULT_TIMECODE_SCALE, None, []
    for element_id, payload, size in _children(data, segment[0], segment[1]):
        if element_id == _INFO_ID:
            info = (payload, payload + size)
        elif element_id == _CLUSTER_ID:
            clusters.append((payload, payload + size))
    if info is None or not clusters:
        raise ValueError("WebM stream has no clusters")
    for field_id, field_payload, field_size in _children(data, info[0], info[1]):
        if field_id == _TIMECODE_SCALE_ID:
            scale = int.from_bytes(data[field_payload:field_payload + field_size], "big") or _DEFAULT_TIMECODE_SCALE

    ticks = []
    for start, end in clusters:
        cluster_tick = None
        for element_id, payload, size in _children(data, start, end):
            if element_id == _TIMECODE_ID:
                cluster_tick = int.from_bytes(data[payload:payload + size], "big")
            elif element_id == _SIMPLE_BLOCK_ID and cluster_tick is not None:
                ticks.append(cluster_tick + _block_timecode(data, payload))
            elif element_id == _BLOCK_GROUP_ID and cluster_tick is not None:
                for group_id, group_payload, group_size in _children(data, payload, payload + size):
                    if group_id == _BLOCK_ID:
                        ticks.append(cluster_tick + _block_timecode(data, group_payload))
    if not ticks:
        raise ValueError("WebM stream has no blocks")
    return [tick * scale / 1_000_000 for tick in ticks]


def _real_duration_ms(data: bytes) -> float:
    """Audio length in milliseconds, from the packet count rather than the timeline.

    A discontinuity anywhere in the stream leaves the packet count accurate while making the
    last timecode useless, so the length is the packet count times the typical gap between
    packets. Duration here is only metadata for upstream: each packet is still decoded in full,
    so being a little off is harmless while being minutes off is not.
    """
    timecodes = _block_timecodes_ms(data)
    gaps = sorted(later - earlier for earlier, later in zip(timecodes, timecodes[1:]) if later > earlier)
    if not gaps:
        return timecodes[0]
    return len(timecodes) * gaps[len(gaps) // 2]


def repair_webm_duration(audio_bytes: bytes) -> bytes:
    """Rewrite an inflated WebM Duration in place so Groq will accept the upload.

    Best effort by design: anything unclear or unparseable returns the original bytes, since
    repairing metadata is never a reason to refuse a recording.
    """
    try:
        offset, width, declared = _declared_duration(audio_bytes)
        real = _real_duration_ms(audio_bytes)
        if real <= 0 or 0 < declared <= real * _DURATION_SLACK + _DURATION_SLACK_MS:
            return audio_bytes
        patched = bytearray(audio_bytes)
        struct.pack_into(">f" if width == 4 else ">d", patched, offset, real)
    except Exception:
        return audio_bytes
    logger.info(
        "Repaired WebM duration metadata: declared %.1fs, actual %.1fs",
        declared / 1000,
        real / 1000,
    )
    return bytes(patched)


def _transcribe_urllib(
    audio_bytes: bytes,
    mime_type: str,
    api_key: str,
    model: str,
    prompt: Optional[str] = None,
    language: Optional[str] = None,
) -> str:
    """Fallback transcription using standard library urllib."""
    import urllib.error
    import urllib.request
    import uuid

    ext = extension_for_mime(mime_type)
    filename = f"audio.{ext}"
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"

    body = bytearray()

    def add_field(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(f"{value}\r\n".encode("utf-8"))

    add_field("model", model)
    add_field("response_format", "json")
    if prompt:
        add_field("prompt", prompt)
    if language:
        add_field("language", language)

    # File field
    clean_mime = mime_type.split(";")[0].strip() or "audio/webm"
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8")
    )
    body.extend(f"Content-Type: {clean_mime}\r\n\r\n".encode("utf-8"))
    body.extend(audio_bytes)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    req = urllib.request.Request(
        GROQ_TRANSCRIPTION_URL,
        data=bytes(body),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "Agent-Hub/1.0",
        },
        method="POST",
    )

    last_status: Optional[int] = None
    last_message = ""
    for attempt in range(MAX_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return str(data.get("text", "")).strip()
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_body)
                last_message = err_json.get("error", {}).get("message", err_body)
            except Exception:
                last_message = err_body or str(err)
            last_status = err.code
            if err.code in RETRYABLE_STATUS and attempt < MAX_ATTEMPTS - 1:
                delay = _retry_delay(attempt, err)
                logger.warning(
                    "Groq returned %s (attempt %s/%s). Retrying in %.1fs...",
                    err.code,
                    attempt + 1,
                    MAX_ATTEMPTS,
                    delay,
                )
                time.sleep(delay)
                continue
            _raise_groq_error(last_status, last_message)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < MAX_ATTEMPTS - 1:
                delay = _retry_delay(attempt)
                logger.warning(
                    "Groq request exception: %s (attempt %s/%s). Retrying in %.1fs...",
                    exc,
                    attempt + 1,
                    MAX_ATTEMPTS,
                    delay,
                )
                time.sleep(delay)
                continue
            raise GroqTransientError(f"Groq connection error after {MAX_ATTEMPTS} attempts: {exc}") from exc

    _raise_groq_error(last_status, last_message)


def _transcribe_requests(
    audio_bytes: bytes,
    mime_type: str,
    api_key: str,
    model: str,
    prompt: Optional[str] = None,
    language: Optional[str] = None,
) -> str:
    """Transcribe audio using the requests library with retry on server errors."""
    ext = extension_for_mime(mime_type)
    filename = f"recording.{ext}"
    clean_mime = EXT_TO_MIME.get(ext) or mime_type.split(";")[0].strip() or "audio/webm"

    files = {
        "file": (filename, audio_bytes, clean_mime),
    }
    data = {
        "model": model,
        "response_format": "json",
    }
    if prompt:
        data["prompt"] = prompt
    if language:
        data["language"] = language

    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Agent-Hub/1.0",
    }

    last_response = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            response = requests.post(
                GROQ_TRANSCRIPTION_URL,
                headers=headers,
                files=files,
                data=data,
                timeout=30,
            )
            last_response = response
            if response.status_code == 200:
                result = response.json()
                return str(result.get("text", "")).strip()

            # Retry transient rate-limit and server errors.
            if response.status_code in RETRYABLE_STATUS and attempt < MAX_ATTEMPTS - 1:
                delay = _retry_delay(attempt, response)
                logger.warning(
                    "Groq returned %s (attempt %s/%s). Retrying in %.1fs...",
                    response.status_code,
                    attempt + 1,
                    MAX_ATTEMPTS,
                    delay,
                )
                time.sleep(delay)
                continue
            break
        except requests.RequestException as exc:
            if attempt < MAX_ATTEMPTS - 1:
                delay = _retry_delay(attempt)
                logger.warning(
                    "Groq request exception: %s (attempt %s/%s). Retrying in %.1fs...",
                    exc,
                    attempt + 1,
                    MAX_ATTEMPTS,
                    delay,
                )
                time.sleep(delay)
                continue
            raise GroqTransientError(f"Groq connection error after {MAX_ATTEMPTS} attempts: {exc}") from exc

    if last_response is None:
        raise GroqTransientError("No response received from Groq")

    err_text = last_response.text
    req_id = last_response.headers.get("x-groq-id", "unknown")
    try:
        err_json = last_response.json()
        msg = err_json.get("error", {}).get("message", err_text)
    except Exception:
        msg = err_text

    logger.error("Groq API error (%s, req_id=%s): %s", last_response.status_code, req_id, msg)
    _raise_groq_error(last_response.status_code, msg)


def transcribe(
    audio_bytes: bytes,
    mime_type: str = "audio/webm",
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    prompt: Optional[str] = None,
    language: Optional[str] = None,
) -> str:
    """Transcribe raw audio bytes to text using Groq Whisper.

    Args:
        audio_bytes: Raw binary content of the recorded audio file.
        mime_type: MIME type of audio (e.g. 'audio/webm', 'audio/mp4').
        api_key: Optional Groq API key. If not provided, falls back to env or saved file.
        model: Model name. Defaults to 'whisper-large-v3-turbo'.
        prompt: Optional context prompt to guide transcription.
        language: Optional language code (e.g. 'en').

    Returns:
        Transcribed text string.
    """
    if not audio_bytes:
        raise ValueError("No audio data provided for transcription")

    resolved_key = get_api_key(api_key)
    if not resolved_key:
        raise ValueError(
            "Groq API key not configured. Enter your API key in the Hub settings or set GROQ_API_KEY."
        )

    resolved_model = normalize_model(model)

    if mime_type.split(";")[0].strip().lower() in _WEBM_MIME_TYPES:
        audio_bytes = repair_webm_duration(audio_bytes)

    if requests is not None:
        return _transcribe_requests(
            audio_bytes,
            mime_type,
            resolved_key,
            resolved_model,
            prompt=prompt,
            language=language,
        )
    return _transcribe_urllib(
        audio_bytes,
        mime_type,
        resolved_key,
        resolved_model,
        prompt=prompt,
        language=language,
    )

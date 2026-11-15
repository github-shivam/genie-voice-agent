import random
import time
from collections.abc import Iterator

import httpx

from .config import get_settings

BASE_URL = "https://api.elevenlabs.io/v1"

TIMEOUT = httpx.Timeout(60.0, connect=10.0)
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
MAX_RETRY_AFTER_SECS = 5.0


class ElevenLabsError(Exception):
    """`status` is the HTTP status from ElevenLabs, or None for network/config errors."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=TIMEOUT)
    return _client


def _headers() -> dict[str, str]:
    key = get_settings().elevenlabs_api_key
    if not key:
        raise ElevenLabsError("ELEVENLABS_API_KEY is not set")
    return {"xi-api-key": key}


def _backoff_secs(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return min(float(retry_after), MAX_RETRY_AFTER_SECS)
        except ValueError:
            pass
    return 0.5 * (2**attempt) + random.uniform(0, 0.25)


def _post(path: str, label: str, stream: bool = False, **kwargs) -> httpx.Response:
    """POST with retries on rate limits, 5xx and network errors.

    Returns the final response when it is not retryable; raises ElevenLabsError once
    retries are exhausted. With `stream=True` the body of a 200 response is left unread
    for the caller to iterate and close; error bodies are read so `.text` works.
    """
    headers = {**_headers(), **kwargs.pop("headers", {})}
    last: ElevenLabsError | None = None
    for attempt in range(MAX_ATTEMPTS):
        retry_after = None
        try:
            request = _http().build_request("POST", f"{BASE_URL}{path}", headers=headers, **kwargs)
            resp = _http().send(request, stream=stream)
            if stream and resp.status_code != 200:
                resp.read()
        except httpx.RequestError as e:
            last = ElevenLabsError(f"{label} request failed: {e!r}")
        else:
            if resp.status_code not in RETRY_STATUSES:
                return resp
            retry_after = resp.headers.get("retry-after")
            last = ElevenLabsError(
                f"{label} failed ({resp.status_code}): {resp.text[:200]}", resp.status_code
            )
        if attempt < MAX_ATTEMPTS - 1:
            time.sleep(_backoff_secs(attempt, retry_after))
    assert last is not None
    raise last


def _keyterms() -> list[str]:
    raw = get_settings().elevenlabs_keyterms
    return [t.strip() for t in raw.split(",") if t.strip()]


def realtime_keyterms() -> list[str]:
    """Realtime Scribe accepts at most 50 terms of up to 20 characters each."""
    return [t for t in _keyterms() if len(t) <= 20][:50]


def transcribe(audio: bytes, mime_type: str, filename: str = "audio.webm") -> str:
    s = get_settings()
    # Transcripts feed an LLM, so non-speech tags like "(laughter)" would only add noise.
    data: dict[str, str | list[str]] = {
        "model_id": s.elevenlabs_stt_model,
        "tag_audio_events": "false",
    }
    if s.elevenlabs_language_code:
        data["language_code"] = s.elevenlabs_language_code
    if s.elevenlabs_stt_model == "scribe_v2":
        data["no_verbatim"] = "true"  # drop filler words and false starts
    if terms := _keyterms():
        data["keyterms"] = terms  # sent as a repeated form field

    resp = _post(
        "/speech-to-text",
        "STT",
        data=data,
        files={"file": (filename, audio, mime_type)},
    )
    if resp.status_code != 200:
        raise ElevenLabsError(f"STT failed ({resp.status_code}): {resp.text[:200]}", resp.status_code)
    return resp.json().get("text", "").strip()


def realtime_scribe_token() -> str:
    """Single-use token (valid 15 minutes) so the browser never sees the API key."""
    resp = _post("/single-use-token/realtime_scribe", "Token")
    if resp.status_code != 200:
        raise ElevenLabsError(
            f"Token request failed ({resp.status_code}): {resp.text[:200]}", resp.status_code
        )
    token = resp.json().get("token")
    if not token:
        raise ElevenLabsError("Token response had no token", resp.status_code)
    return token


def _tts_body(text: str) -> dict:
    s = get_settings()
    body: dict = {
        "text": text,
        "model_id": s.elevenlabs_tts_model,
        "voice_settings": {
            "stability": s.elevenlabs_stability,
            "similarity_boost": s.elevenlabs_similarity,
        },
    }
    if s.elevenlabs_language_code:
        body["language_code"] = s.elevenlabs_language_code
    return body


def _tts_request(text: str) -> dict:
    return {
        "params": {"output_format": "mp3_44100_128"},
        "headers": {"Accept": "audio/mpeg"},
        "json": _tts_body(text),
    }


def synthesize(text: str) -> bytes:
    resp = _post(
        f"/text-to-speech/{get_settings().elevenlabs_voice_id}", "TTS", **_tts_request(text)
    )
    if resp.status_code != 200:
        raise ElevenLabsError(f"TTS failed ({resp.status_code}): {resp.text[:200]}", resp.status_code)
    return resp.content


def _iter_and_close(resp: httpx.Response) -> Iterator[bytes]:
    try:
        yield from resp.iter_bytes()
    finally:
        resp.close()


def synthesize_stream(text: str) -> Iterator[bytes]:
    """Yield MP3 chunks as ElevenLabs produces them.

    The request is sent, retried and status-checked before this returns, so failures
    raise here rather than part-way through the response.
    """
    resp = _post(
        f"/text-to-speech/{get_settings().elevenlabs_voice_id}/stream",
        "TTS",
        stream=True,
        **_tts_request(text),
    )
    if resp.status_code != 200:
        raise ElevenLabsError(f"TTS failed ({resp.status_code}): {resp.text[:200]}", resp.status_code)
    return _iter_and_close(resp)

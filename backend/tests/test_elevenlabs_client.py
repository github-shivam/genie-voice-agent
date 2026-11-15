import json
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from app import elevenlabs_client as eleven
from app import main
from app.config import Settings
from app.tts_text import normalize_for_speech


@pytest.fixture
def settings(monkeypatch):
    s = Settings(_env_file=None, elevenlabs_api_key="test-key")
    monkeypatch.setattr(eleven, "get_settings", lambda: s)
    monkeypatch.setattr(eleven.time, "sleep", lambda secs: None)
    return s


def use_transport(monkeypatch, handler):
    monkeypatch.setattr(eleven, "_client", httpx.Client(transport=httpx.MockTransport(handler)))


def test_synthesize_sends_v4_voice_settings_without_style_or_speed(settings, monkeypatch):
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = json.loads(request.content)
        seen["key"] = request.headers["xi-api-key"]
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b"mp3-bytes")

    use_transport(monkeypatch, handler)
    assert eleven.synthesize("Hello there.") == b"mp3-bytes"
    assert seen["key"] == "test-key"
    assert "output_format=mp3_44100_128" in seen["url"]
    assert seen["body"]["model_id"] == "eleven_v4_turbo"
    assert seen["body"]["voice_settings"] == {"stability": 0.5, "similarity_boost": 0.75}
    assert "language_code" not in seen["body"]


def test_synthesize_sends_language_code_when_configured(settings, monkeypatch):
    settings.elevenlabs_language_code = "en"
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=b"x")

    use_transport(monkeypatch, handler)
    eleven.synthesize("Hi.")
    assert seen["body"]["language_code"] == "en"


def test_retries_on_429_then_succeeds(settings, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, headers={"retry-after": "1"}, text="slow down")
        return httpx.Response(200, content=b"ok")

    use_transport(monkeypatch, handler)
    assert eleven.synthesize("Hi.") == b"ok"
    assert len(calls) == 3


def test_gives_up_after_max_attempts_and_keeps_status(settings, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, text="busy")

    use_transport(monkeypatch, handler)
    with pytest.raises(eleven.ElevenLabsError) as exc:
        eleven.synthesize("Hi.")
    assert exc.value.status == 429
    assert len(calls) == eleven.MAX_ATTEMPTS


def test_client_errors_are_not_retried(settings, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, text="bad key")

    use_transport(monkeypatch, handler)
    with pytest.raises(eleven.ElevenLabsError) as exc:
        eleven.synthesize("Hi.")
    assert exc.value.status == 401
    assert len(calls) == 1


def test_network_errors_become_elevenlabs_errors(settings, monkeypatch):
    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    use_transport(monkeypatch, handler)
    with pytest.raises(eleven.ElevenLabsError) as exc:
        eleven.synthesize("Hi.")
    assert exc.value.status is None


def test_missing_key_is_reported(monkeypatch):
    monkeypatch.setattr(eleven, "get_settings", lambda: Settings(_env_file=None))
    with pytest.raises(eleven.ElevenLabsError, match="not set"):
        eleven.synthesize("Hi.")


def test_transcribe_uses_scribe_v2_options(settings, monkeypatch):
    settings.elevenlabs_keyterms = "Avahi, Genie"
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = request.content.decode("latin-1")
        return httpx.Response(200, json={"text": "  what is the policy  "})

    use_transport(monkeypatch, handler)
    assert eleven.transcribe(b"audio", "audio/webm") == "what is the policy"
    body = seen["body"]
    assert 'name="model_id"' in body and "scribe_v2" in body
    assert "tag_audio_events" in body and "false" in body
    assert "no_verbatim" in body
    assert body.count('name="keyterms"') == 2


def test_voice_error_mapping():
    assert main._voice_error(eleven.ElevenLabsError("x", 429), "TTS").status_code == 429
    assert main._voice_error(eleven.ElevenLabsError("x", 503), "TTS").status_code == 503
    assert main._voice_error(eleven.ElevenLabsError("x"), "TTS").status_code == 503
    assert main._voice_error(eleven.ElevenLabsError("x", 401), "TTS").status_code == 502


def test_synthesize_stream_yields_chunks_from_stream_endpoint(settings, monkeypatch):
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        return httpx.Response(200, content=b"abcdef")

    use_transport(monkeypatch, handler)
    assert b"".join(eleven.synthesize_stream("Hi.")) == b"abcdef"
    assert seen["path"].endswith(f"/text-to-speech/{settings.elevenlabs_voice_id}/stream")


def test_synthesize_stream_raises_before_returning_on_error(settings, monkeypatch):
    use_transport(monkeypatch, lambda request: httpx.Response(422, text="bad model"))
    with pytest.raises(eleven.ElevenLabsError) as exc:
        eleven.synthesize_stream("Hi.")
    assert exc.value.status == 422
    assert "bad model" in str(exc.value)


def test_synthesize_stream_retries_before_first_byte(settings, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, content=b"ok")

    use_transport(monkeypatch, handler)
    assert b"".join(eleven.synthesize_stream("Hi.")) == b"ok"
    assert len(calls) == 2


def test_realtime_token_requests_realtime_scribe_scope(settings, monkeypatch):
    seen = {}

    def handler(request: httpx.Request):
        seen["method"], seen["path"] = request.method, request.url.path
        return httpx.Response(200, json={"token": "sutkn_123"})

    use_transport(monkeypatch, handler)
    assert eleven.realtime_scribe_token() == "sutkn_123"
    assert (seen["method"], seen["path"]) == ("POST", "/v1/single-use-token/realtime_scribe")


def test_token_route_returns_token_and_maps_errors(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(main.eleven, "realtime_scribe_token", lambda: "sutkn_abc")
    res = client.post("/api/stt/token")
    assert res.status_code == 200
    assert res.json()["token"] == "sutkn_abc"

    def boom():
        raise eleven.ElevenLabsError("rate limited", 429)

    monkeypatch.setattr(main.eleven, "realtime_scribe_token", boom)
    assert client.post("/api/stt/token").status_code == 429


def test_realtime_keyterms_respect_sdk_limits(settings):
    settings.elevenlabs_keyterms = "Avahi, " + "x" * 21 + ", Genie, "
    assert eleven.realtime_keyterms() == ["Avahi", "Genie"]


def test_tts_route_streams_normalized_text(monkeypatch):
    spoken = {}

    def fake_stream(text):
        spoken["text"] = text
        return iter([b"au", b"dio"])

    monkeypatch.setattr(main.eleven, "synthesize_stream", fake_stream)
    client = TestClient(main.app)
    res = client.post("/api/tts", json={"text": "It costs $45.67."})
    assert res.status_code == 200
    assert res.headers["content-type"] == "audio/mpeg"
    assert res.content == b"audio"
    assert spoken["text"] == "It costs forty-five dollars and sixty-seven cents."


def test_tts_route_non_streaming_fallback(monkeypatch):
    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None, elevenlabs_tts_stream=False))
    monkeypatch.setattr(main.eleven, "synthesize", lambda text: b"whole-clip")
    res = TestClient(main.app).post("/api/tts", json={"text": "Hello."})
    assert res.status_code == 200
    assert res.content == b"whole-clip"


def test_tts_route_reports_the_spoken_text(monkeypatch):
    """The browser needs the normalized words to tell Genie's echo from the person."""
    monkeypatch.setattr(main.eleven, "synthesize_stream", lambda text: iter([b"audio"]))
    res = TestClient(main.app).post("/api/tts", json={"text": "It costs $45.67, café."})
    assert res.status_code == 200
    spoken = unquote(res.headers["X-Spoken-Text"])
    assert spoken == normalize_for_speech("It costs $45.67, café.")
    assert "forty-five dollars" in spoken and "$" not in spoken


def test_tts_route_reports_the_spoken_text_without_streaming(monkeypatch):
    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None, elevenlabs_tts_stream=False))
    monkeypatch.setattr(main.eleven, "synthesize", lambda text: b"whole-clip")
    res = TestClient(main.app).post("/api/tts", json={"text": "Priority P1 has 3 teams."})
    assert unquote(res.headers["X-Spoken-Text"]) == normalize_for_speech("Priority P1 has 3 teams.")


def test_spoken_text_header_is_exposed_to_other_origins():
    res = TestClient(main.app).options(
        "/api/tts",
        headers={
            "Origin": main.get_settings().frontend_origin,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert res.status_code == 200
    # Simple (non-preflight) responses list the exposed headers.
    res = TestClient(main.app).get("/health", headers={"Origin": main.get_settings().frontend_origin})
    assert "X-Spoken-Text" in res.headers.get("access-control-expose-headers", "")


def test_tts_route_maps_upstream_errors(monkeypatch):
    def boom(text):
        raise eleven.ElevenLabsError("TTS failed (429)", 429)

    monkeypatch.setattr(main.eleven, "synthesize_stream", boom)
    res = TestClient(main.app).post("/api/tts", json={"text": "Hello."})
    assert res.status_code == 429

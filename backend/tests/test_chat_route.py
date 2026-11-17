import pytest
from fastapi.testclient import TestClient

from app import main
from app.incident_sources import IncidentSourceError
from app.schemas import ChatResponse

from .helpers import TESTER, login


def _raise(exc):
    def run(*args, **kwargs):
        raise exc

    return run


@pytest.mark.parametrize(
    "status, expected",
    [(None, 503), (503, 503), (429, 503), (401, 502), (404, 502)],
)
def test_incident_source_errors_map_to_http_status(monkeypatch, status, expected):
    monkeypatch.setattr(main, "run_chat", _raise(IncidentSourceError("boom", status)))
    res = TestClient(main.app).post("/api/chat", json={"message": "latest on INC0010002"})
    assert res.status_code == expected
    assert "boom" not in res.json()["detail"]


def test_incident_context_is_passed_through(monkeypatch):
    seen = {}

    def fake(question, context):
        seen["args"] = (question, context)
        return ChatResponse(answer="a", spoken="s", grounded=False, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    client = TestClient(main.app)
    res = client.post("/api/chat", json={"message": " is it resolved? ", "incident_context": "INC0010002"})
    assert res.status_code == 200
    assert res.json()["kind"] == "kb" and res.json()["incident"] is None
    assert seen["args"] == ("is it resolved?", "INC0010002")

    client.post("/api/chat", json={"message": "hi"})
    assert seen["args"] == ("hi", None)


def test_invalid_incident_context_is_rejected():
    res = TestClient(main.app).post(
        "/api/chat", json={"message": "hi", "incident_context": "not-an-incident"}
    )
    assert res.status_code == 422


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
@pytest.mark.parametrize("message", ["", "   ", "\n\t  \n"])
def test_an_empty_or_blank_message_is_rejected_before_any_work(monkeypatch, path, message):
    # Stripped, it is an empty question: the router, the KB and the model must never see it.
    monkeypatch.setattr(main, "run_chat", _raise(AssertionError("must not run")))  # both routes use it
    res = TestClient(main.app).post(path, json={"message": message})
    assert res.status_code == 422


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_the_tester_is_rate_limited_per_ip_before_any_model_call(monkeypatch, accounts, path):
    accounts.chat_rate_limit_per_minute = 3
    calls = []

    def fake(question, context):
        calls.append(question)
        return ChatResponse(answer="a", spoken="s", grounded=False, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    client = TestClient(main.app, client=("203.0.113.9", 1))
    login(client, TESTER)
    codes = [client.post(path, json={"message": "hi"}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert len(calls) == 3  # the refused questions cost nothing
    refused = client.post(path, json={"message": "hi"})
    assert refused.json()["detail"] == "Too many questions. Please wait a moment and try again."

    # Another address has its own budget, and the two routes share one.
    other = TestClient(main.app, client=("198.51.100.7", 1))
    login(other, TESTER)
    assert other.post("/api/chat", json={"message": "hi"}).status_code == 200
    assert other.post("/api/chat/stream", json={"message": "hi"}).status_code == 200


def test_chat_has_its_own_budget_apart_from_speech(monkeypatch, accounts):
    accounts.chat_rate_limit_per_minute = 1
    accounts.rate_limit_per_minute = 1
    monkeypatch.setattr(
        main, "run_chat", lambda q, c: ChatResponse(answer="a", spoken="s", grounded=False, sources=[])
    )
    monkeypatch.setattr(main.eleven, "synthesize_stream", lambda t: iter([b"x"]))
    client = TestClient(main.app)
    login(client, TESTER)
    assert client.post("/api/tts", json={"text": "hi"}).status_code == 200
    assert client.post("/api/chat", json={"message": "hi"}).status_code == 200  # TTS did not use it up
    assert client.post("/api/chat", json={"message": "hi"}).status_code == 429


def test_the_length_limit_counts_the_message_without_surrounding_spaces(monkeypatch):
    seen = []

    def fake(question, context):
        seen.append(question)
        return ChatResponse(answer="a", spoken="s", grounded=False, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    client = TestClient(main.app)
    assert client.post("/api/chat", json={"message": "  " + "a" * 2000 + "  "}).status_code == 200
    assert seen == ["a" * 2000]
    assert client.post("/api/chat", json={"message": "a" * 2001}).status_code == 422

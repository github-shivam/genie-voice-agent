import pytest
from fastapi.testclient import TestClient

from app import main
from app.incident_sources import IncidentSourceError
from app.schemas import ChatResponse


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

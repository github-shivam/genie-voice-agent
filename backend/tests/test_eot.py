"""Semantic end of turn: the detector, the pause it leads to, and /api/voice/end-of-turn."""

import time

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app import eot, main
from app.config import Settings
from app.prompts import END_OF_TURN_TOOL

from .helpers import TESTER, login

REAL_RELATION = eot.relation


class FakeClient:
    def __init__(self, content=None, error=None, delay=0.0):
        self.content = content if content is not None else []
        self.error = error
        self.delay = delay
        self.requests = []

    def converse(self, **kwargs):
        self.requests.append(kwargs)
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return {"output": {"message": {"content": self.content}}}


def _said(data):
    return [{"toolUse": {"toolUseId": "t", "name": "end_of_turn", "input": data}}]


def _detector(client):
    return eot.ModelEndOfTurnDetector("haiku", 60, client=lambda: client)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"complete": True, "confidence": 0.9}, 0.9),
        ({"complete": False, "confidence": 0.8}, pytest.approx(0.2)),
        ({"complete": True, "confidence": 7}, 1.0),  # clamped
        ({"complete": True, "confidence": "high"}, None),
        ({"complete": "yes", "confidence": 0.9}, None),
        ({}, None),
    ],
)
def test_the_models_judgement_becomes_a_probability(data, expected):
    assert _detector(FakeClient(_said(data))).predict("what is", "") == expected


def test_no_tool_call_means_unknown():
    assert _detector(FakeClient([{"text": "done"}])).predict("hi", "") is None


def test_the_detector_uses_a_forced_tool_and_sees_the_conversation():
    client = FakeClient(_said({"complete": True, "confidence": 1}))
    _detector(client).predict("the second one", "User: any P1s?\nAssistant: Three. Which one?")
    req = client.requests[0]
    assert req["toolConfig"]["toolChoice"] == {"tool": {"name": "end_of_turn"}}
    assert req["toolConfig"]["tools"] == [END_OF_TURN_TOOL]
    assert "temperature" not in req["inferenceConfig"]
    assert req["inferenceConfig"]["maxTokens"] == 60
    text = req["messages"][0]["content"][0]["text"]
    assert "Which one?" in text and "the second one" in text


def _settings(**kw):
    defaults = dict(
        eot_enabled=True,
        eot_min_silence_ms=500,
        eot_max_silence_ms=2500,
        eot_fallback_silence_ms=800,
        eot_complete_threshold=0.7,
    )
    return Settings(_env_file=None, **{**defaults, **kw})


@pytest.mark.parametrize(
    ("p", "wait"),
    [(None, 800), (1.0, 500), (0.7, 500), (0.35, 1500), (0.0, 2500)],
)
def test_the_pause_follows_the_probability(p, wait):
    assert eot.wait_ms(p, _settings()) == wait


def test_a_max_below_the_min_never_makes_the_pause_shorter_than_the_min():
    assert eot.wait_ms(0.0, _settings(eot_max_silence_ms=100)) == 500


def test_detection_is_off_by_default_and_needs_a_model():
    assert eot.detector(Settings(_env_file=None)) is None
    assert eot.detector(_settings(eot_model_id="", talker_model_id="")) is None
    d = eot.detector(_settings(eot_model_id="", talker_model_id="talker"))
    assert isinstance(d, eot.ModelEndOfTurnDetector) and d.model_id == "talker"
    assert eot.detector(_settings(eot_model_id="eot")).model_id == "eot"


def test_a_failing_detector_gives_no_probability():
    err = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Converse")
    assert eot.predict("hi", "", _detector(FakeClient(error=err))) is None

    class Broken:
        def predict(self, partial, history):
            raise RuntimeError("boom")

    assert eot.predict("hi", "", Broken()) is None


# --- the route ------------------------------------------------------------------------------


def _use(monkeypatch, settings, detector=None):
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    if detector is not None:
        monkeypatch.setattr(main.eot, "detector", lambda s=None: detector)


class Fixed:
    def __init__(self, p, delay=0.0):
        self.p, self.delay, self.seen = p, delay, []

    def predict(self, partial, history):
        self.seen.append((partial, history))
        time.sleep(self.delay)
        return self.p


def _ask(client=None, **body):
    client = client or TestClient(main.app)
    return client.post("/api/voice/end-of-turn", json={"partial": "what is", **body})


def test_the_route_says_the_fixed_pause_when_detection_is_off(monkeypatch):
    _use(monkeypatch, Settings(_env_file=None))
    assert _ask().json() == {"probability": None, "wait_ms": 800, "source": "off"}


def test_the_route_turns_the_probability_into_a_pause(monkeypatch):
    d = Fixed(0.0)
    _use(monkeypatch, _settings(), d)
    res = _ask(history=[{"role": "user", "text": "hello"}, {"role": "assistant", "text": "Hi!"}])
    assert res.json() == {"probability": 0.0, "wait_ms": 2500, "source": "model"}
    assert d.seen == [("what is", "User: hello\nAssistant: Hi!")]


def test_a_slow_detector_is_not_waited_for(monkeypatch):
    _use(monkeypatch, _settings(eot_timeout_ms=50), Fixed(1.0, delay=0.5))
    started = time.monotonic()
    assert _ask().json() == {"probability": None, "wait_ms": 800, "source": "fallback"}
    assert time.monotonic() - started < 0.4


def test_an_empty_transcript_is_refused(monkeypatch):
    _use(monkeypatch, _settings(), Fixed(1.0))
    assert _ask(partial="").status_code == 422


def test_the_token_carries_the_turn_taking_settings(monkeypatch):
    _use(monkeypatch, _settings(eot_model_id="eot", eot_stable_ms=250, eot_timeout_ms=700))
    monkeypatch.setattr(main.eleven, "realtime_scribe_token", lambda: "tok")
    assert TestClient(main.app).post("/api/stt/token").json()["turn_taking"] == {
        "enabled": True,
        "stable_ms": 250,
        "timeout_ms": 700,
        "fallback_silence_ms": 800,
        "max_silence_ms": 2500,
        "relation_enabled": False,
        "relation_timeout_ms": 1500,
    }
    _use(monkeypatch, Settings(_env_file=None))
    assert TestClient(main.app).post("/api/stt/token").json()["turn_taking"]["enabled"] is False


# --- what a remark made while Genie works means -----------------------------------------------


def _relation_settings(monkeypatch, **kw):
    s = Settings(_env_file=None, **{"voice_relation_enabled": True, **kw})
    monkeypatch.setattr(main, "get_settings", lambda: s)
    monkeypatch.setattr(eot, "get_settings", lambda: s)
    return s


def _relation_said(relation):
    return [{"toolUse": {"toolUseId": "t", "name": "utterance_relation", "input": {"relation": relation}}}]


@pytest.mark.parametrize(
    ("relation", "expected"),
    [("continuation", "continuation"), ("cancel", "cancel"), ("new_question", "new_question"), ("maybe", None)],
)
def test_the_relation_comes_from_a_forced_tool_call(monkeypatch, relation, expected):
    _relation_settings(monkeypatch, voice_relation_model_id="rel")
    client = FakeClient(_relation_said(relation))
    got = eot.classify_relation("what is the", "latency of tts", "User: hi", client=lambda: client)
    assert got == expected
    req = client.requests[0]
    assert req["modelId"] == "rel" and req["toolConfig"]["toolChoice"] == {"tool": {"name": "utterance_relation"}}
    assert "temperature" not in req["inferenceConfig"]
    text = req["messages"][0]["content"][0]["text"]
    assert "Question being worked on: what is the" in text and "What the user just said: latency of tts" in text


def test_the_relation_model_is_off_by_default_and_falls_back_to_the_talkers():
    assert eot.relation_model(Settings(_env_file=None)) == ""
    s = Settings(_env_file=None, voice_relation_enabled=True, talker_model_id="talker")
    assert eot.relation_model(s) == "talker"


def _ask_relation(**body):
    return TestClient(main.app).post(
        "/api/voice/relation", json={"previous": "what is the", "utterance": "latency", **body}
    )


def test_the_relation_route_is_a_new_question_when_off(monkeypatch):
    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None))
    assert _ask_relation().json() == {"relation": "new_question", "source": "off"}


def test_the_relation_route_returns_the_models_judgement(monkeypatch):
    _relation_settings(monkeypatch)
    seen = []
    monkeypatch.setattr(main.eot, "relation", lambda p, u, h: seen.append((p, u, h)) or "continuation")
    res = _ask_relation(history=[{"role": "user", "text": "hello"}])
    assert res.json() == {"relation": "continuation", "source": "model"}
    assert seen == [("what is the", "latency", "User: hello")]


def test_a_slow_or_failing_relation_model_means_a_new_question(monkeypatch):
    _relation_settings(monkeypatch, voice_relation_timeout_ms=50)
    monkeypatch.setattr(main.eot, "relation", lambda p, u, h: time.sleep(0.5) or "cancel")
    started = time.monotonic()
    assert _ask_relation().json() == {"relation": "new_question", "source": "fallback"}
    assert time.monotonic() - started < 0.4

    _relation_settings(monkeypatch)
    err = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "Converse")
    monkeypatch.setattr(main.eot, "relation", REAL_RELATION)
    monkeypatch.setattr(main.eot, "classify_relation", lambda *a, **kw: (_ for _ in ()).throw(err))
    assert _ask_relation().json() == {"relation": "new_question", "source": "fallback"}


def test_the_token_says_when_remarks_can_be_judged(monkeypatch):
    _relation_settings(monkeypatch, voice_relation_timeout_ms=900)
    monkeypatch.setattr(main.eleven, "realtime_scribe_token", lambda: "tok")
    tt = TestClient(main.app).post("/api/stt/token").json()["turn_taking"]
    assert tt["relation_enabled"] is True and tt["relation_timeout_ms"] == 900


def test_the_route_needs_sign_in_and_has_its_own_cap_that_uses_no_questions(monkeypatch, accounts):
    assert _ask().status_code == 401
    accounts.turn_taking_rate_limit_per_minute = 3
    monkeypatch.setattr(main.eot, "detector", lambda s=None: Fixed(1.0))
    tester = TestClient(main.app, client=("203.0.113.9", 1))
    login(tester, TESTER)
    assert [_ask(tester).status_code for _ in range(4)] == [200, 200, 200, 429]
    assert tester.get("/api/auth/usage").json()["remaining"] == accounts.tester_questions_per_hour

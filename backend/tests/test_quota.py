"""The tester's hourly question limit, and the owner having none."""

import pytest
from fastapi.testclient import TestClient

from app import main, quota
from app.rate_limit import RateLimiter
from app.schemas import ChatResponse

from .helpers import OWNER, TESTER, login

ANSWER = ChatResponse(answer="a", spoken="s", grounded=False, sources=[])


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch, accounts):
    """The hourly limiter on a clock the test moves, with the configured limit."""
    c = Clock()
    monkeypatch.setattr(
        quota, "_hourly", RateLimiter(accounts.tester_questions_per_hour, quota.HOUR_SECS, clock=c)
    )
    return c


@pytest.fixture
def answered(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "run_chat", lambda q, c: calls.append(q) or ANSWER)
    monkeypatch.setattr(main.eleven, "synthesize_stream", lambda t: iter([b"x"]))
    monkeypatch.setattr(main.eleven, "realtime_scribe_token", lambda: "tok")
    return calls


@pytest.fixture
def no_per_ip_limit(accounts):
    """Per-IP caps high enough not to get in the way of counting questions."""
    accounts.chat_rate_limit_per_minute = 10_000
    accounts.rate_limit_per_minute = 10_000


def _client(who, host="203.0.113.9"):
    client = TestClient(main.app, client=(host, 1))
    login(client, who)
    return client


def _ask(client, path="/api/chat"):
    return client.post(path, json={"message": "hi"})


def test_the_tester_gets_30_questions_then_a_clear_429(clock, answered, no_per_ip_limit):
    tester = _client(TESTER)
    codes = [_ask(tester).status_code for _ in range(30)]
    assert codes == [200] * 30
    clock.now += 600  # ten minutes after the first question
    res = _ask(tester)
    assert res.status_code == 429
    assert res.json()["detail"] == (
        "You've used your 30 questions for this hour. You can ask again in 50 minutes."
    )
    assert res.headers["retry-after"] == "3000"
    assert len(answered) == 30  # the refused question cost nothing


def test_a_question_frees_up_an_hour_after_it_was_asked(clock, answered, no_per_ip_limit):
    tester = _client(TESTER)
    assert _ask(tester).status_code == 200  # at 0 s
    clock.now += 60
    for _ in range(29):  # at 60 s
        assert _ask(tester).status_code == 200
    clock.now += 3539  # 1 s before the first question is an hour old
    res = _ask(tester)
    assert res.status_code == 429 and res.headers["retry-after"] == "1"
    assert "1 minute." in res.json()["detail"]
    clock.now += 1
    assert _ask(tester).status_code == 200
    assert _ask(tester).status_code == 429


def test_the_limit_follows_the_account_not_the_address(clock, answered, no_per_ip_limit):
    here, there = _client(TESTER, "203.0.113.9"), _client(TESTER, "198.51.100.7")
    for _ in range(15):
        assert _ask(here).status_code == 200
        assert _ask(there).status_code == 200
    assert _ask(here).status_code == 429
    assert _ask(there).status_code == 429


def test_both_chat_routes_share_the_count(clock, answered, no_per_ip_limit):
    tester = _client(TESTER)
    for i in range(30):
        assert _ask(tester, "/api/chat" if i % 2 else "/api/chat/stream").status_code == 200
    assert _ask(tester, "/api/chat").status_code == 429
    assert _ask(tester, "/api/chat/stream").status_code == 429


def test_speech_calls_do_not_use_up_questions(clock, answered, no_per_ip_limit):
    tester = _client(TESTER)
    for _ in range(40):
        assert tester.post("/api/tts", json={"text": "hi"}).status_code == 200
        assert tester.post("/api/stt/token").status_code == 200
    assert tester.get("/api/auth/usage").json()["remaining"] == 30


def test_a_question_refused_for_asking_too_fast_keeps_its_hourly_slot(clock, answered, accounts):
    accounts.chat_rate_limit_per_minute = 2
    tester = _client(TESTER)
    assert [_ask(tester).status_code for _ in range(4)] == [200, 200, 429, 429]
    assert tester.get("/api/auth/usage").json()["remaining"] == 28


def test_the_limit_comes_from_config(clock, answered, no_per_ip_limit, accounts, monkeypatch):
    accounts.tester_questions_per_hour = 3
    monkeypatch.setattr(quota, "_hourly", None)  # built from the setting on first use
    tester = _client(TESTER)
    assert [_ask(tester).status_code for _ in range(4)] == [200, 200, 200, 429]
    assert "your 3 questions" in _ask(tester).json()["detail"]


def test_the_owner_has_no_limit_at_all(clock, answered, accounts):
    accounts.chat_rate_limit_per_minute = 2
    accounts.rate_limit_per_minute = 2
    owner = _client(OWNER)
    for i in range(100):
        assert _ask(owner, "/api/chat" if i % 2 else "/api/chat/stream").status_code == 200
    for _ in range(5):
        assert owner.post("/api/tts", json={"text": "hi"}).status_code == 200
    assert len(answered) == 100


def test_the_owner_does_not_use_up_the_testers_questions(clock, answered, no_per_ip_limit):
    owner, tester = _client(OWNER), _client(TESTER)
    for _ in range(40):
        assert _ask(owner).status_code == 200
    assert tester.get("/api/auth/usage").json()["remaining"] == 30


# --- /api/auth/usage ----------------------------------------------------------------------


def test_usage_counts_down_and_says_when_the_next_question_frees_up(clock, answered, no_per_ip_limit):
    tester = _client(TESTER)
    assert tester.get("/api/auth/usage").json() == {"limit": 30, "remaining": 30, "resets_in_secs": None}
    _ask(tester)
    assert tester.get("/api/auth/usage").json() == {"limit": 30, "remaining": 29, "resets_in_secs": 3600}
    for _ in range(29):
        _ask(tester)
    clock.now += 60
    assert tester.get("/api/auth/usage").json() == {"limit": 30, "remaining": 0, "resets_in_secs": 3540}


def test_reading_usage_uses_nothing_up(clock, answered):
    tester = _client(TESTER)
    for _ in range(50):
        tester.get("/api/auth/usage")
    assert tester.get("/api/auth/usage").json()["remaining"] == 30


def test_the_owner_has_no_usage_limit(clock):
    owner = _client(OWNER)
    assert owner.get("/api/auth/usage").json() == {"limit": None, "remaining": None, "resets_in_secs": None}


def test_usage_needs_sign_in(accounts):
    assert TestClient(main.app).get("/api/auth/usage").status_code == 401

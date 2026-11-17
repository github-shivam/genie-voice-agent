import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main, sessions, users

from .helpers import OWNER, TESTER, login


@pytest.fixture
def client(accounts):
    return TestClient(main.app)


def test_login_signs_in_and_sets_a_safe_cookie(client):
    res = login(client)
    assert res.json() == {"name": "Shivam", "username": "owner.shivam"}
    cookie = res.headers["set-cookie"].lower()
    assert sessions.COOKIE_NAME in cookie
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    assert client.get("/api/auth/me").json() == {"name": "Shivam", "username": "owner.shivam"}


def test_the_tester_can_log_in_too(client):
    assert login(client, TESTER).json() == {"name": "Priya", "username": "tester"}


def test_the_cookie_is_secure_when_configured(client, accounts):
    accounts.session_cookie_secure = True
    assert "secure" in login(client).headers["set-cookie"].lower()


def test_me_is_null_when_nobody_is_signed_in(client):
    res = client.get("/api/auth/me")
    assert res.status_code == 200 and res.json() is None


@pytest.mark.parametrize("path", ["/api/auth/signup", "/api/auth/config"])
def test_there_is_no_sign_up_and_no_config_route(client, path):
    body = {**OWNER, "username": "someone", "confirm_password": OWNER["password"]}
    assert client.post(path, json=body).status_code in (404, 405)
    assert client.get(path).status_code in (404, 405)


def test_login_ignores_the_case_of_the_username(client):
    res = client.post("/api/auth/login", json={"username": "Owner.SHIVAM", "password": OWNER["password"]})
    assert res.status_code == 200
    assert client.get("/api/auth/me").json()["username"] == "owner.shivam"


@pytest.mark.parametrize(
    "body",
    [
        {"username": "owner.shivam", "password": "wrong-password"},
        {"username": "tester", "password": OWNER["password"]},
        {"username": "nobody", "password": "a-long-password"},
    ],
)
def test_failed_login_gives_the_same_message_for_every_cause(client, body):
    res = client.post("/api/auth/login", json=body)
    assert res.status_code == 401 and res.json()["detail"] == "Incorrect username or password."
    assert client.get("/api/auth/me").json() is None


def _old_account(accounts, username="kenji", password="a-long-password") -> int:
    """An account made through the old sign-up: in the database, but not configured."""
    with closing(sqlite3.connect(accounts.users_db_path)) as conn, conn:
        cur = conn.execute(
            "INSERT INTO users (username, name, password_hash, created_at, session_key) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, "Kenji", users.hash_password(password), "2026-01-01 00:00:00", "old-key"),
        )
        return cur.lastrowid


def test_an_old_account_can_no_longer_log_in_and_its_cookie_stops_working(client, accounts):
    user_id = _old_account(accounts)
    res = client.post("/api/auth/login", json={"username": "kenji", "password": "a-long-password"})
    assert res.status_code == 401 and res.json()["detail"] == "Incorrect username or password."

    client.cookies.set(sessions.COOKIE_NAME, sessions.make_token(user_id, "old-key"))
    assert client.get("/api/auth/me").json() is None
    assert client.post("/api/chat", json={"message": "hi"}).status_code == 401


def test_an_account_that_is_no_longer_configured_is_signed_out(client, accounts):
    login(client, TESTER)
    accounts.tester_password = ""  # the tester account is switched off
    assert client.get("/api/auth/me").json() is None
    res = client.post("/api/auth/login", json={"username": "tester", "password": TESTER["password"]})
    assert res.status_code == 401


def test_logout_clears_the_cookie(client):
    login(client)
    res = client.post("/api/auth/logout")
    assert res.status_code == 200
    assert client.get("/api/auth/me").json() is None


def test_a_copied_cookie_stops_working_after_logout(client):
    login(client)
    copy = TestClient(main.app)
    copy.cookies.set(sessions.COOKIE_NAME, client.cookies[sessions.COOKIE_NAME])
    assert copy.get("/api/auth/me").json()["username"] == "owner.shivam"

    assert client.post("/api/auth/logout").status_code == 200
    assert copy.get("/api/auth/me").json() is None


def test_logging_in_again_after_logout_works(client):
    login(client)
    client.post("/api/auth/logout")
    login(client)
    assert client.get("/api/auth/me").json()["username"] == "owner.shivam"


def test_logout_when_not_signed_in_is_fine(client):
    assert client.post("/api/auth/logout").status_code == 200


def _owner_row() -> users.User:
    return users.authenticate(OWNER["username"], OWNER["password"])


def test_a_forged_or_expired_cookie_signs_nobody_in(client):
    user = _owner_row()
    for bad in ["garbage", sessions.make_token(user.id, user.session_key, now=1)]:  # the second expired long ago
        client.cookies.set(sessions.COOKIE_NAME, bad)
        assert client.get("/api/auth/me").json() is None


def test_a_valid_token_for_a_deleted_user_signs_nobody_in(client):
    client.cookies.set(sessions.COOKIE_NAME, sessions.make_token(9999, "some-key"))
    assert client.get("/api/auth/me").json() is None


def test_a_token_with_the_wrong_session_key_signs_nobody_in(client):
    user = _owner_row()
    client.cookies.set(sessions.COOKIE_NAME, sessions.make_token(user.id, "not-" + user.session_key))
    assert client.get("/api/auth/me").json() is None


def _recreate_the_database(accounts):
    """data/genie.db is deleted and starts over (the accounts are created again at startup);
    data/session_secret is kept."""
    Path(accounts.users_db_path).unlink()
    users.sync_accounts(accounts)


def test_an_old_cookie_does_not_sign_in_after_the_database_is_recreated(client, accounts):
    login(client)
    old_id = _owner_row().id
    _recreate_the_database(accounts)
    assert _owner_row().id == old_id  # the id was given out again

    assert client.get("/api/auth/me").json() is None
    fresh = TestClient(main.app)
    login(fresh)
    assert fresh.get("/api/auth/me").json()["username"] == "owner.shivam"


def test_login_is_rate_limited_for_everyone(client, accounts):
    accounts.auth_rate_limit_per_minute = 3
    codes = [
        client.post("/api/auth/login", json={"username": "x", "password": "y"}).status_code
        for _ in range(3)
    ]
    body = {"username": OWNER["username"], "password": OWNER["password"]}
    codes += [client.post("/api/auth/login", json=body).status_code for _ in range(2)]
    assert codes == [401, 401, 401, 429, 429]  # the owner is not exempt here


def test_the_password_never_appears_in_a_response(client):
    res = login(client)
    assert OWNER["password"] not in res.text and "hash" not in res.text.lower()


# --- sign-in is always required -----------------------------------------------------------

PROTECTED = [
    ("post", "/api/chat", {"json": {"message": "hi"}}),
    ("post", "/api/chat/stream", {"json": {"message": "hi"}}),
    ("post", "/api/tts", {"json": {"text": "hi"}}),
    ("post", "/api/stt/token", {}),
    ("post", "/api/stt", {"files": {"file": ("a.webm", b"x", "audio/webm")}}),
    ("get", "/api/greeting", {}),
    ("get", "/api/auth/usage", {}),
]


@pytest.fixture
def no_work(monkeypatch):
    """Stub what the endpoints would call, so only the sign-in check is under test."""
    from app.schemas import ChatResponse

    monkeypatch.setattr(
        main, "run_chat", lambda q, c: ChatResponse(answer="a", spoken="s", grounded=False, sources=[])
    )
    monkeypatch.setattr(main.eleven, "synthesize_stream", lambda t: iter([b"x"]))
    monkeypatch.setattr(main.eleven, "realtime_scribe_token", lambda: "tok")
    monkeypatch.setattr(main.eleven, "transcribe", lambda *a: "hello")


@pytest.mark.parametrize("who", [OWNER, TESTER], ids=["owner", "tester"])
@pytest.mark.parametrize("method, url, kwargs", PROTECTED)
def test_nobody_gets_401_and_both_accounts_get_in(client, no_work, method, url, kwargs, who):
    res = getattr(client, method)(url, **kwargs)
    assert res.status_code == 401 and res.json()["detail"] == "Please sign in to use Genie."

    login(client, who)
    assert getattr(client, method)(url, **kwargs).status_code == 200


def test_a_forged_cookie_is_refused(client, no_work):
    client.cookies.set(sessions.COOKIE_NAME, "forged.value")
    assert client.post("/api/tts", json={"text": "hi"}).status_code == 401


@pytest.mark.parametrize("method, url, kwargs", PROTECTED)
def test_a_cookie_from_before_the_database_was_recreated_is_refused(
    client, accounts, no_work, method, url, kwargs
):
    login(client)
    assert getattr(client, method)(url, **kwargs).status_code == 200
    _recreate_the_database(accounts)
    res = getattr(client, method)(url, **kwargs)
    assert res.status_code == 401 and res.json()["detail"] == "Please sign in to use Genie."


def test_health_and_the_login_routes_stay_open(client):
    assert client.get("/health").status_code == 200
    assert client.get("/api/auth/me").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200
    login(client)


def test_cors_allows_the_login_cookie_from_the_frontend(client):
    res = client.options(
        "/api/auth/login",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert res.headers["access-control-allow-credentials"] == "true"
    assert res.headers["access-control-allow-origin"] == "http://localhost:5173"

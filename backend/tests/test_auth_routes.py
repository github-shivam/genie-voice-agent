from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main, sessions, users

GOOD = {
    "name": "Shivam",
    "username": "shivam.p",
    "password": "a-long-password",
    "confirm_password": "a-long-password",
}


@pytest.fixture
def client(accounts):
    return TestClient(main.app)


def _signup(client, **overrides):
    return client.post("/api/auth/signup", json={**GOOD, **overrides})


def test_signup_creates_the_account_signs_in_and_sets_a_safe_cookie(client):
    res = _signup(client)
    assert res.status_code == 200
    assert res.json() == {"name": "Shivam", "username": "shivam.p"}
    cookie = res.headers["set-cookie"].lower()
    assert sessions.COOKIE_NAME in cookie
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    assert client.get("/api/auth/me").json() == {"name": "Shivam", "username": "shivam.p"}


def test_the_cookie_is_secure_when_configured(client, accounts):
    accounts.session_cookie_secure = True
    assert "secure" in _signup(client).headers["set-cookie"].lower()


def test_me_is_null_for_a_guest(client):
    res = client.get("/api/auth/me")
    assert res.status_code == 200 and res.json() is None


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"name": ""}, "name"),
        ({"name": "R2D2"}, "name"),
        ({"username": "ab"}, "username"),
        ({"username": "has space"}, "username"),
        ({"password": "short", "confirm_password": "short"}, "at least 8"),
        ({"confirm_password": "something-else-entirely"}, "do not match"),
    ],
)
def test_signup_rejects_bad_input_with_a_plain_message(client, overrides, message):
    res = _signup(client, **overrides)
    assert res.status_code == 422
    assert isinstance(res.json()["detail"], str) and message in res.json()["detail"].lower()
    assert client.get("/api/auth/me").json() is None  # nothing was created or signed in


def test_signup_with_a_taken_username_is_409_in_any_case(client):
    assert _signup(client).status_code == 200
    other = TestClient(main.app)
    res = other.post("/api/auth/signup", json={**GOOD, "username": "SHIVAM.P", "name": "Other"})
    assert res.status_code == 409 and "taken" in res.json()["detail"]


def test_signup_needs_the_confirm_field(client):
    body = {k: v for k, v in GOOD.items() if k != "confirm_password"}
    assert client.post("/api/auth/signup", json=body).status_code == 422


def test_login_with_username_and_password_only(client):
    _signup(client)
    other = TestClient(main.app)
    res = other.post("/api/auth/login", json={"username": "Shivam.P", "password": GOOD["password"]})
    assert res.status_code == 200 and res.json()["name"] == "Shivam"
    assert other.get("/api/auth/me").json()["username"] == "shivam.p"


@pytest.mark.parametrize(
    "body",
    [
        {"username": "shivam.p", "password": "wrong-password"},
        {"username": "nobody", "password": "a-long-password"},
    ],
)
def test_failed_login_gives_the_same_message_for_both_causes(client, body):
    _signup(client)
    other = TestClient(main.app)
    res = other.post("/api/auth/login", json=body)
    assert res.status_code == 401 and res.json()["detail"] == "Incorrect username or password."
    assert other.get("/api/auth/me").json() is None


def test_logout_clears_the_cookie(client):
    _signup(client)
    res = client.post("/api/auth/logout")
    assert res.status_code == 200
    assert client.get("/api/auth/me").json() is None


def test_a_copied_cookie_stops_working_after_logout(client):
    _signup(client)
    copy = TestClient(main.app)
    copy.cookies.set(sessions.COOKIE_NAME, client.cookies[sessions.COOKIE_NAME])
    assert copy.get("/api/auth/me").json()["username"] == "shivam.p"

    assert client.post("/api/auth/logout").status_code == 200
    assert copy.get("/api/auth/me").json() is None


def test_logging_in_again_after_logout_works(client):
    _signup(client)
    client.post("/api/auth/logout")
    res = client.post("/api/auth/login", json={"username": "shivam.p", "password": GOOD["password"]})
    assert res.status_code == 200
    assert client.get("/api/auth/me").json()["username"] == "shivam.p"


def test_logout_as_a_guest_is_fine(client):
    assert client.post("/api/auth/logout").status_code == 200


def test_a_forged_or_expired_cookie_is_a_guest(client):
    user = users.create_user("shivam", "Shivam", "a-long-password")
    for bad in ["garbage", sessions.make_token(user.id, user.session_key, now=1)]:  # the second expired long ago
        client.cookies.set(sessions.COOKIE_NAME, bad)
        assert client.get("/api/auth/me").json() is None


def test_a_valid_token_for_a_deleted_user_is_a_guest(client):
    client.cookies.set(sessions.COOKIE_NAME, sessions.make_token(9999, "some-key"))
    assert client.get("/api/auth/me").json() is None


def test_a_token_with_the_wrong_session_key_is_a_guest(client):
    user = users.create_user("shivam", "Shivam", "a-long-password")
    client.cookies.set(sessions.COOKIE_NAME, sessions.make_token(user.id, "not-" + user.session_key))
    assert client.get("/api/auth/me").json() is None


def _recreate_the_database(accounts):
    """data/genie.db is deleted and starts over; data/session_secret is kept."""
    Path(accounts.users_db_path).unlink()


def test_an_old_cookie_does_not_sign_in_as_the_new_account_with_the_same_id(client, accounts):
    old = _signup(client)
    assert old.status_code == 200
    _recreate_the_database(accounts)
    newcomer = TestClient(main.app)
    assert _signup(newcomer, name="Priya", username="priya").status_code == 200
    assert users.get_user(1).username == "priya"  # the id was given out again

    assert client.get("/api/auth/me").json() is None
    assert newcomer.get("/api/auth/me").json() == {"name": "Priya", "username": "priya"}


def test_signup_and_login_are_rate_limited(client, accounts):
    accounts.auth_rate_limit_per_minute = 3
    codes = [
        client.post("/api/auth/login", json={"username": "x", "password": "y"}).status_code
        for _ in range(5)
    ]
    assert codes == [401, 401, 401, 429, 429]


def test_the_password_never_appears_in_a_response(client):
    res = _signup(client)
    assert GOOD["password"] not in res.text and "hash" not in res.text.lower()


# --- optional sign-in ---------------------------------------------------------------------

PROTECTED = [
    ("post", "/api/chat", {"json": {"message": "hi"}}),
    ("post", "/api/chat/stream", {"json": {"message": "hi"}}),
    ("post", "/api/tts", {"json": {"text": "hi"}}),
    ("post", "/api/stt/token", {}),
    ("post", "/api/stt", {"files": {"file": ("a.webm", b"x", "audio/webm")}}),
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


@pytest.mark.parametrize("method, url, kwargs", PROTECTED)
def test_guests_can_use_everything_by_default(client, no_work, method, url, kwargs):
    assert getattr(client, method)(url, **kwargs).status_code == 200


@pytest.mark.parametrize("method, url, kwargs", PROTECTED)
def test_with_auth_required_guests_get_401_and_signed_in_users_do_not(
    client, accounts, no_work, method, url, kwargs
):
    accounts.auth_required = True
    res = getattr(client, method)(url, **kwargs)
    assert res.status_code == 401 and res.json()["detail"] == "Please sign in to use Genie."

    _signup(client)
    assert getattr(client, method)(url, **kwargs).status_code == 200


def test_with_auth_required_a_forged_cookie_is_refused(client, accounts, no_work):
    accounts.auth_required = True
    client.cookies.set(sessions.COOKIE_NAME, "forged.value")
    assert client.post("/api/tts", json={"text": "hi"}).status_code == 401


@pytest.mark.parametrize("method, url, kwargs", PROTECTED)
def test_with_auth_required_a_cookie_for_a_deleted_account_is_refused(
    client, accounts, no_work, method, url, kwargs
):
    accounts.auth_required = True
    _signup(client)
    assert getattr(client, method)(url, **kwargs).status_code == 200
    _recreate_the_database(accounts)
    res = getattr(client, method)(url, **kwargs)
    assert res.status_code == 401 and res.json()["detail"] == "Please sign in to use Genie."


@pytest.mark.parametrize("method, url, kwargs", PROTECTED)
def test_with_auth_required_an_old_cookie_is_refused_after_its_id_is_reused(
    client, accounts, no_work, method, url, kwargs
):
    accounts.auth_required = True
    _signup(client)
    _recreate_the_database(accounts)
    _signup(TestClient(main.app), name="Priya", username="priya")
    assert getattr(client, method)(url, **kwargs).status_code == 401


def test_health_and_auth_routes_stay_open_when_auth_is_required(client, accounts):
    accounts.auth_required = True
    assert client.get("/health").status_code == 200
    assert client.get("/api/auth/me").status_code == 200
    assert client.get("/api/auth/config").status_code == 200
    assert _signup(client).status_code == 200


def test_the_frontend_can_ask_whether_sign_in_is_required(client, accounts):
    # Open to anyone, signed in or not: the page needs the answer before it knows who is there.
    assert client.get("/api/auth/config").json() == {"required": False}
    accounts.auth_required = True
    assert client.get("/api/auth/config").json() == {"required": True}
    _signup(client)
    assert client.get("/api/auth/config").json() == {"required": True}


def test_the_config_says_nothing_about_accounts(client, accounts):
    accounts.auth_required = True
    assert set(client.get("/api/auth/config").json()) == {"required"}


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

import json
import time
from contextlib import closing

import pytest

from app import sessions, users


@pytest.fixture(autouse=True)
def _accounts(accounts):
    return accounts


def test_password_hash_is_salted_scrypt_and_verifies():
    a, b = users.hash_password("correct horse"), users.hash_password("correct horse")
    assert a != b and a.startswith("scrypt$")
    assert "correct horse" not in a
    assert users.verify_password("correct horse", a)
    assert not users.verify_password("wrong horse", a)


@pytest.mark.parametrize("stored", ["", "plain", "scrypt$1$2", "md5$1$2$3$4$5", "scrypt$x$8$1$AA==$AA=="])
def test_verify_never_raises_on_a_malformed_hash(stored):
    assert users.verify_password("anything", stored) is False


def test_create_and_authenticate():
    user = users.create_user("shivam.p", "Shivam", "a-long-password")
    assert (user.username, user.name) == ("shivam.p", "Shivam") and user.id > 0
    got = users.authenticate("shivam.p", "a-long-password")
    assert got == user
    assert users.get_user(user.id) == user


def test_wrong_password_and_unknown_user_are_both_none():
    users.create_user("shivam", "Shivam", "a-long-password")
    assert users.authenticate("shivam", "nope-nope-nope") is None
    assert users.authenticate("nobody", "a-long-password") is None


def test_username_is_case_insensitive_for_login_and_uniqueness():
    users.create_user("Shivam", "Shivam", "a-long-password")
    assert users.authenticate("shIVAM", "a-long-password") is not None
    with pytest.raises(users.UsernameTaken):
        users.create_user("SHIVAM", "Someone Else", "another-password")


def test_password_is_not_stored_in_the_clear():
    import sqlite3

    users.create_user("shivam", "Shivam", "a-long-password")
    row = sqlite3.connect(users._path()).execute("SELECT * FROM users").fetchone()
    assert "a-long-password" not in " ".join(str(v) for v in row)


def test_unknown_user_costs_a_hash_so_timing_does_not_reveal_usernames(monkeypatch):
    calls = []
    real = users.verify_password
    monkeypatch.setattr(users, "verify_password", lambda p, s: calls.append(1) or real(p, s))
    users.authenticate("nobody", "whatever-it-is")
    assert calls == [1]


@pytest.mark.parametrize("name", ["Shivam", "Mary-Jane O'Neil", "J. R. Smith", "Zoë", "李雷", "  Anna   Maria "])
def test_good_names(name):
    assert users.clean_name(name) == " ".join(name.split())


@pytest.mark.parametrize(
    "name",
    ["", "   ", "R2D2", "Bob<script>", "a" * 41, "'; DROP TABLE", "Bell\x07", "Nul\x00l", "-dash", "😀", "Name:"],
)
def test_bad_names(name):
    with pytest.raises(ValueError):
        users.clean_name(name)


def test_line_breaks_inside_a_name_become_a_single_space():
    assert users.clean_name("Anna\n\tMaria") == "Anna Maria"


@pytest.mark.parametrize("username", ["abc", "shivam.pal", "a_b-c.9", "X" * 30])
def test_good_usernames(username):
    assert users.clean_username(username) == username


@pytest.mark.parametrize("username", ["", "ab", "x" * 31, "has space", ".leading", "-lead", "semi;colon", "ünï"])
def test_bad_usernames(username):
    with pytest.raises(ValueError):
        users.clean_username(username)


def test_password_length_rules():
    assert users.check_password("12345678") == "12345678"
    with pytest.raises(ValueError):
        users.check_password("1234567")
    with pytest.raises(ValueError):
        users.check_password("x" * 129)


# --- session tokens -----------------------------------------------------------------------


def test_token_round_trip_and_expiry():
    token = sessions.make_token(42, "key-a", now=1000)
    assert sessions.read_token(token, now=1001) == (42, "key-a")
    assert sessions.read_token(token, now=1000 + sessions.max_age() + 1) is None


def test_tampered_tokens_are_rejected():
    token = sessions.make_token(42, "key-a")
    payload, signature = token.split(".")
    forged = sessions.make_token(7, "key-a").split(".")[0]
    for bad in [
        f"{forged}.{signature}",  # another user's payload with this signature
        f"{payload}.{signature[:-2]}AA",
        payload,
        token + ".extra",
        ".",
        "",
        None,
        "not a token",
    ]:
        assert sessions.read_token(bad) is None


def test_a_token_signed_with_another_secret_is_rejected(accounts):
    token = sessions.make_token(42, "key-a")
    accounts.session_secret = "a-different-secret"
    sessions._secret.cache_clear()
    assert sessions.read_token(token) is None


def test_secret_is_generated_once_and_kept_when_not_configured(accounts, tmp_path, monkeypatch):
    accounts.session_secret = ""
    monkeypatch.setattr(sessions, "BACKEND_DIR", tmp_path)
    sessions._secret.cache_clear()
    first = sessions._secret()
    assert (tmp_path / sessions.SECRET_FILE).read_text().strip().encode() == first
    sessions._secret.cache_clear()
    assert sessions._secret() == first  # survives a "restart"


def test_a_token_is_valid_for_the_configured_number_of_days(accounts):
    accounts.session_days = 1
    now = time.time()
    token = sessions.make_token(1, "key-a", now=now)
    assert sessions.read_token(token, now=now + 23 * 3600) == (1, "key-a")
    assert sessions.read_token(token, now=now + 25 * 3600) is None


def _signed(body: dict) -> str:
    payload = sessions._b64(json.dumps(body).encode())
    return f"{payload}.{sessions._sign(payload)}"


def test_a_signed_token_without_a_session_key_is_rejected(accounts):
    # The format before session keys: still correctly signed, but it must not sign anyone in.
    exp = int(time.time()) + 3600
    assert sessions.read_token(_signed({"uid": 1, "exp": exp})) is None
    for key in ["", None, 5]:
        assert sessions.read_token(_signed({"uid": 1, "key": key, "exp": exp})) is None


def test_every_account_gets_its_own_session_key(accounts):
    a = users.create_user("shivam", "Shivam", "a-long-password")
    b = users.create_user("priya", "Priya", "a-long-password")
    assert a.session_key and b.session_key and a.session_key != b.session_key
    assert users.get_user(a.id).session_key == a.session_key
    assert users.authenticate("shivam", "a-long-password").session_key == a.session_key
    assert a.session_key not in repr(a)  # never ends up in a log line


def test_rotating_a_session_key_changes_only_that_account(accounts):
    a = users.create_user("shivam", "Shivam", "a-long-password")
    b = users.create_user("priya", "Priya", "a-long-password")
    users.rotate_session_key(a.id)
    new = users.get_user(a.id).session_key
    assert new and new != a.session_key
    assert users.get_user(b.id).session_key == b.session_key


def test_a_database_from_before_session_keys_gets_them(accounts):
    import sqlite3

    with closing(sqlite3.connect(accounts.users_db_path)) as conn, conn:
        conn.execute(
            """CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        for name in ["shivam", "priya"]:
            conn.execute(
                "INSERT INTO users (username, name, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (name, name.title(), users.hash_password("a-long-password"), "2026-01-01 00:00:00"),
            )
    first, second = users.get_user(1), users.get_user(2)
    assert first.session_key and second.session_key and first.session_key != second.session_key
    assert users.get_user(1).session_key == first.session_key  # given once, then kept

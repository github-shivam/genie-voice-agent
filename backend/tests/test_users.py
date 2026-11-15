import time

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
    token = sessions.make_token(42, now=1000)
    assert sessions.read_token(token, now=1001) == 42
    assert sessions.read_token(token, now=1000 + sessions.max_age() + 1) is None


def test_tampered_tokens_are_rejected():
    token = sessions.make_token(42)
    payload, signature = token.split(".")
    forged = sessions.make_token(7).split(".")[0]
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
    token = sessions.make_token(42)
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
    token = sessions.make_token(1, now=now)
    assert sessions.read_token(token, now=now + 23 * 3600) == 1
    assert sessions.read_token(token, now=now + 25 * 3600) is None

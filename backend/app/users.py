"""Accounts: a username, the name Genie should call the person, and a hashed password.

There is no sign-up. Exactly two accounts can be used, both set in config: the owner and the
tester (OWNER_* and TESTER_* in backend/.env). `sync_accounts` writes them into a local SQLite
file when the backend starts. Rows for any other username (accounts from before sign-up was
removed) are left in the file but can no longer sign in.

Passwords are hashed with scrypt from the standard library, so there is nothing extra to install.
"""

import base64
import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .config import Settings, get_settings

log = logging.getLogger("voice_ai_genie")

BACKEND_DIR = Path(__file__).resolve().parent.parent

OWNER = "owner"
TESTER = "tester"

MIN_PASSWORD = 8
MAX_PASSWORD = 128
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1

# A name is spoken aloud and put into prompts, so it is letters, spaces, apostrophes, hyphens
# and dots only: no digits, symbols, angle brackets or control characters.
_NAME_RE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ '’.\-]){0,39}$")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,29}$")


class AccountConfigError(ValueError):
    """The OWNER_* or TESTER_* settings are not usable. The message names the setting, never the
    password."""


@dataclass
class User:
    id: int
    username: str
    name: str
    # Random per account and carried in the login cookie, so a cookie only fits the account it was
    # issued for: a recreated database gives a new account with a reused id a different key.
    session_key: str = field(default="", repr=False)
    # OWNER or TESTER while the username is one of the configured accounts, otherwise None (and
    # then the account may not sign in).
    role: str | None = None


@dataclass(frozen=True)
class AccountSpec:
    """One configured account, already checked."""

    role: str
    username: str
    name: str
    password: str = field(repr=False)


def clean_name(value: str) -> str:
    """The name with whitespace collapsed. Raises ValueError with a message for the person."""
    name = " ".join(value.split())
    if not name:
        raise ValueError("Please enter the name Genie should call you.")
    if not _NAME_RE.match(name):
        raise ValueError(
            "Use up to 40 letters for your name (spaces, apostrophes, hyphens and dots are fine)."
        )
    return name


def clean_username(value: str) -> str:
    username = value.strip()
    if not _USERNAME_RE.match(username):
        raise ValueError(
            "A username is 3 to 30 characters: letters, digits, dots, hyphens or underscores."
        )
    return username


def check_password(value: str) -> str:
    if len(value) < MIN_PASSWORD:
        raise ValueError(f"Use at least {MIN_PASSWORD} characters for your password.")
    if len(value) > MAX_PASSWORD:
        raise ValueError(f"Use at most {MAX_PASSWORD} characters for your password.")
    return value


# --- the configured accounts --------------------------------------------------------------


def _raw_accounts(s: Settings) -> list[tuple[str, str, str, str, str]]:
    """(role, settings prefix, username, name, password) for each account, as configured."""
    return [
        (OWNER, "OWNER", s.owner_username.strip(), s.owner_name, s.owner_password),
        (TESTER, "TESTER", s.tester_username.strip(), s.tester_name, s.tester_password),
    ]


def _roles(s: Settings) -> dict[str, str]:
    """Lower-case username -> role, for the accounts that have both a username and a password."""
    return {
        username.lower(): role
        for role, _, username, _, password in _raw_accounts(s)
        if username and password
    }


def role_of(username: str, settings: Settings | None = None) -> str | None:
    """OWNER, TESTER, or None for a username that is not one of the configured accounts."""
    return _roles(settings or get_settings()).get(username.strip().lower())


def configured_accounts(settings: Settings | None = None) -> list[AccountSpec]:
    """The accounts to create, checked. One with an empty username or password is left out.
    Raises AccountConfigError for a bad username, name or password, or one username used twice."""
    s = settings or get_settings()
    specs: list[AccountSpec] = []
    for role, prefix, username, name, password in _raw_accounts(s):
        if not username or not password:
            continue
        try:
            username = clean_username(username)
        except ValueError as e:
            raise AccountConfigError(f"{prefix}_USERNAME: {e}") from None
        try:
            name = clean_name(name)
        except ValueError as e:
            raise AccountConfigError(f"{prefix}_NAME: {e}") from None
        try:
            check_password(password)
        except ValueError as e:
            raise AccountConfigError(f"{prefix}_PASSWORD: {e}") from None
        specs.append(AccountSpec(role, username, name, password))
    if len({spec.username.lower() for spec in specs}) < len(specs):
        raise AccountConfigError("OWNER_USERNAME and TESTER_USERNAME must be different.")
    return specs


def sync_accounts(settings: Settings | None = None) -> list[User]:
    """Make the database hold the configured accounts: add a missing one, and bring an existing
    one's username spelling, name and password up to date. A changed password also gives the
    account a new session key, so every login made with the old one ends. Run at startup."""
    s = settings or get_settings()
    specs = configured_accounts(s)
    configured = {spec.role for spec in specs}
    for role, prefix, *_ in _raw_accounts(s):
        if role not in configured:
            log.warning(
                "%s_USERNAME or %s_PASSWORD is not set, so there is no %s account.",
                prefix,
                prefix,
                role,
            )
    synced: list[User] = []
    with closing(_connect()) as conn:
        for spec in specs:
            row = conn.execute(
                "SELECT id, username, name, password_hash, session_key FROM users "
                "WHERE username = ?",
                (spec.username,),
            ).fetchone()
            with conn:
                if row is None:
                    user_id = _insert(conn, spec.username, spec.name, spec.password)
                    log.info("Created the %s account.", spec.role)
                else:
                    user_id = row["id"]
                    _update(conn, row, spec)
            synced.append(_user(_select(conn, user_id), s))
    return synced


def _insert(conn: sqlite3.Connection, username: str, name: str, password: str) -> int:
    created = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "INSERT INTO users (username, name, password_hash, created_at, session_key) "
        "VALUES (?, ?, ?, ?, ?)",
        (username, name, hash_password(password), created, secrets.token_hex(16)),
    )
    return cur.lastrowid


def _update(conn: sqlite3.Connection, row: sqlite3.Row, spec: AccountSpec) -> None:
    if row["username"] != spec.username or row["name"] != spec.name:
        conn.execute(
            "UPDATE users SET username = ?, name = ? WHERE id = ?",
            (spec.username, spec.name, row["id"]),
        )
    if not verify_password(spec.password, row["password_hash"]):
        conn.execute(
            "UPDATE users SET password_hash = ?, session_key = ? WHERE id = ?",
            (hash_password(spec.password), secrets.token_hex(16), row["id"]),
        )
        log.info("The %s account's password changed, so its old logins have ended.", spec.role)


# --- passwords ----------------------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def hash_password(password: str, salt: bytes | None = None) -> str:
    """`scrypt$n$r$p$salt$hash`, with a random salt unless one is given."""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32
        )
        return hmac.compare_digest(digest, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


@lru_cache
def _dummy_hash() -> str:
    return hash_password("not a real password")


# --- storage ------------------------------------------------------------------------------


def _path() -> Path:
    path = Path(get_settings().users_db_path)
    return path if path.is_absolute() else BACKEND_DIR / path


def _connect() -> sqlite3.Connection:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            session_key TEXT
        )"""
    )
    _add_session_keys(conn)
    return conn


def _add_session_keys(conn: sqlite3.Connection) -> None:
    """Give a database from before session keys the column, and each account a key. Cookies issued
    before then carry no key, so those people sign in once more."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    if "session_key" in columns:
        return
    try:
        with conn:
            conn.execute("ALTER TABLE users ADD COLUMN session_key TEXT")
            conn.execute("UPDATE users SET session_key = lower(hex(randomblob(16)))")
    except sqlite3.OperationalError as e:
        # Another request added the column at the same moment.
        if "duplicate column" not in str(e).lower():
            raise


def _select(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, username, name, session_key FROM users WHERE id = ?", (user_id,)
    ).fetchone()


def _user(row: sqlite3.Row, settings: Settings | None = None) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        name=row["name"],
        session_key=row["session_key"],
        role=role_of(row["username"], settings),
    )


def authenticate(username: str, password: str) -> User | None:
    """The user if it is one of the configured accounts and the password is right. Any other
    username costs the same time as a wrong password, so the response does not show which
    usernames exist."""
    row = None
    if role_of(username) is not None:
        with closing(_connect()) as conn:
            row = conn.execute(
                "SELECT id, username, name, password_hash, session_key FROM users "
                "WHERE username = ?",
                (username.strip(),),
            ).fetchone()
    if row is None:
        verify_password(password, _dummy_hash())
        return None
    return _user(row) if verify_password(password, row["password_hash"]) else None


def rotate_session_key(user_id: int) -> None:
    """Give the account a new session key, so every cookie issued for it so far stops working."""
    with closing(_connect()) as conn:
        with conn:
            conn.execute(
                "UPDATE users SET session_key = ? WHERE id = ?", (secrets.token_hex(16), user_id)
            )


def get_user(user_id: int) -> User | None:
    """The stored account, whatever its username. Its `role` is None when it is not one of the
    configured accounts."""
    with closing(_connect()) as conn:
        row = _select(conn, user_id)
    return _user(row) if row else None

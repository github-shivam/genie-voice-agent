"""Accounts: a username, the name Genie should call the person, and a hashed password.

Stored in a local SQLite file. Passwords are hashed with scrypt from the standard library, so
there is nothing extra to install. There is no email, so there is no password reset.
"""

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .config import get_settings

BACKEND_DIR = Path(__file__).resolve().parent.parent

MIN_PASSWORD = 8
MAX_PASSWORD = 128
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1

# A name is spoken aloud and put into prompts, so it is letters, spaces, apostrophes, hyphens
# and dots only: no digits, symbols, angle brackets or control characters.
_NAME_RE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ '’.\-]){0,39}$")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,29}$")


class UsernameTaken(Exception):
    pass


@dataclass
class User:
    id: int
    username: str
    name: str
    # Random per account and carried in the login cookie, so a cookie only fits the account it was
    # issued for: a recreated database gives a new account with a reused id a different key.
    session_key: str = field(default="", repr=False)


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


def _user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"], username=row["username"], name=row["name"], session_key=row["session_key"]
    )


def create_user(username: str, name: str, password: str) -> User:
    """Add an account. The inputs must already have been cleaned. Raises UsernameTaken."""
    created = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    key = secrets.token_hex(16)
    with closing(_connect()) as conn:
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO users (username, name, password_hash, created_at, session_key) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (username, name, hash_password(password), created, key),
                )
        except sqlite3.IntegrityError as e:
            raise UsernameTaken(username) from e
        return User(id=cur.lastrowid, username=username, name=name, session_key=key)


def authenticate(username: str, password: str) -> User | None:
    """The user if the password is right. An unknown username costs the same time as a wrong
    password, so the response does not show which usernames exist."""
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT id, username, name, password_hash, session_key FROM users WHERE username = ?",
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
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT id, username, name, session_key FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    return _user(row) if row else None

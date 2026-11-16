"""The login cookie: a signed token holding the user id, the account's session key and an expiry.

The token must also carry the account's current session key, so logging out (which gives the
account a new key) revokes every token issued for it before then. The signing secret comes from SESSION_SECRET or, when that is empty,
from a file created on first use so logins survive a restart.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from functools import lru_cache
from pathlib import Path

from .config import get_settings
from .users import BACKEND_DIR

COOKIE_NAME = "genie_session"
SECRET_FILE = "data/session_secret"


@lru_cache
def _secret() -> bytes:
    configured = get_settings().session_secret
    if configured:
        return configured.encode()
    path = Path(BACKEND_DIR / SECRET_FILE)
    if path.exists():
        return path.read_text().strip().encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(32)
    path.write_text(value)
    return value.encode()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())


def max_age() -> int:
    return get_settings().session_days * 24 * 3600


def make_token(user_id: int, key: str, now: float | None = None) -> str:
    """`key` is the account's session key (see users.User), checked against the account on use."""
    body = {
        "uid": user_id,
        "key": key,
        "exp": int((now if now is not None else time.time()) + max_age()),
    }
    payload = _b64(json.dumps(body, separators=(",", ":")).encode())
    return f"{payload}.{_sign(payload)}"


def read_token(token: str | None, now: float | None = None) -> tuple[int, str] | None:
    """The user id and session key in a valid, unexpired token, else None. Never raises.
    The caller must still check that the key matches the account."""
    if not token or token.count(".") != 1:
        return None
    payload, signature = token.split(".")
    try:
        if not hmac.compare_digest(signature, _sign(payload)):
            return None
        body = json.loads(_unb64(payload))
        if body["exp"] < (now if now is not None else time.time()):
            return None
        key = body["key"]
        if not isinstance(key, str) or not key:
            return None
        return int(body["uid"]), key
    except (ValueError, KeyError, TypeError):
        return None

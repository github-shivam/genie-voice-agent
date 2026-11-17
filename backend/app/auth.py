"""Log-in, log-out and who is making a request.

There is no sign-up and no guest use. Only the two configured accounts (the owner and the tester,
see users.py) can sign in, and every chat, speech and greeting endpoint needs one of them.
"""

import hmac
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from . import sessions, users
from .config import get_settings
from .rate_limit import limit_auth
from .schemas import LoginRequest, UserOut

log = logging.getLogger("voice_ai_genie")

router = APIRouter(prefix="/api/auth")

NOT_SIGNED_IN = "Please sign in to use Genie."


def optional_user(request: Request) -> users.User | None:
    """The signed-in user, or None: no cookie, an invalid or expired one, one whose account no
    longer exists, or one for an account that is not configured any more. The cookie's session key
    must match the account's, so a cookie from before the database was recreated never fits a new
    account that was given the same id."""
    token = sessions.read_token(request.cookies.get(sessions.COOKIE_NAME))
    if token is None:
        return None
    user_id, key = token
    user = users.get_user(user_id)
    if user is None or user.role is None or not user.session_key:
        return None
    return user if hmac.compare_digest(user.session_key, key) else None


def current_user(request: Request) -> users.User:
    """The signed-in user; 401 when nobody is."""
    user = optional_user(request)
    if user is None:
        raise HTTPException(401, NOT_SIGNED_IN)
    return user


def _out(user: users.User) -> UserOut:
    return UserOut(name=user.name, username=user.username)


def _start_session(response: Response, user: users.User) -> None:
    response.set_cookie(
        sessions.COOKIE_NAME,
        sessions.make_token(user.id, user.session_key),
        max_age=sessions.max_age(),
        httponly=True,
        samesite="lax",
        secure=get_settings().session_cookie_secure,
        path="/",
    )


@router.post("/login", response_model=UserOut, dependencies=[Depends(limit_auth)])
def login(req: LoginRequest, response: Response):
    user = users.authenticate(req.username, req.password)
    if user is None:
        raise HTTPException(401, "Incorrect username or password.")
    _start_session(response, user)
    return _out(user)


@router.post("/logout")
def logout(response: Response, user: users.User | None = Depends(optional_user)):
    """Clears the cookie and, for a signed-in user, rotates the account's session key, so a copy
    of the cookie stops working too. This signs the account out on every device."""
    if user is not None:
        users.rotate_session_key(user.id)
    response.delete_cookie(sessions.COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me", response_model=UserOut | None)
def me(user: users.User | None = Depends(optional_user)):
    """The signed-in user, or null when nobody is (the page then shows the sign-in card)."""
    return _out(user) if user else None

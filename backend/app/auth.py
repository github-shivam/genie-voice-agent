"""Sign-up, log-in and who is making a request.

Signing in is optional: `current_user` is None for a guest, and the app then simply does not
use a name. With AUTH_REQUIRED=true guests are turned away from the chat and speech endpoints.
"""

import hmac
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from . import sessions, users
from .config import get_settings
from .rate_limit import limit_auth
from .schemas import AuthConfigResponse, LoginRequest, SignupRequest, UserOut

log = logging.getLogger("voice_ai_genie")

router = APIRouter(prefix="/api/auth")

NOT_SIGNED_IN = "Please sign in to use Genie."


def optional_user(request: Request) -> users.User | None:
    """The signed-in user, or None for a guest: no cookie, an invalid or expired one, or one whose
    account no longer exists. The cookie's session key must match the account's, so a cookie from
    before the database was recreated never fits a new account that was given the same id."""
    token = sessions.read_token(request.cookies.get(sessions.COOKIE_NAME))
    if token is None:
        return None
    user_id, key = token
    user = users.get_user(user_id)
    if user is None or not user.session_key:
        return None
    return user if hmac.compare_digest(user.session_key, key) else None


def current_user(request: Request) -> users.User | None:
    """The signed-in user, or None for a guest; 401 for a guest when sign-in is required."""
    user = optional_user(request)
    if user is None and get_settings().auth_required:
        raise HTTPException(401, NOT_SIGNED_IN)
    return user


def access_guard(request: Request) -> None:
    """For endpoints that do not need the user, only to know the person may use them. The same
    check as `current_user`: a signed cookie is not enough, its account must exist and match."""
    if get_settings().auth_required and optional_user(request) is None:
        raise HTTPException(401, NOT_SIGNED_IN)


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


@router.post("/signup", response_model=UserOut, dependencies=[Depends(limit_auth)])
def signup(req: SignupRequest, response: Response):
    try:
        name = users.clean_name(req.name)
        username = users.clean_username(req.username)
        password = users.check_password(req.password)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if req.password != req.confirm_password:
        raise HTTPException(422, "The passwords do not match.")
    try:
        user = users.create_user(username, name, password)
    except users.UsernameTaken:
        raise HTTPException(409, "That username is taken. Please choose another.")
    log.info("New account: user %d", user.id)
    _start_session(response, user)
    return _out(user)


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


@router.get("/config", response_model=AuthConfigResponse)
def auth_config():
    """Whether signing in is required (AUTH_REQUIRED), so the frontend can start at the sign-in card
    and leave out "Continue as guest". Public: it says nothing about any account."""
    return AuthConfigResponse(required=get_settings().auth_required)


@router.get("/me", response_model=UserOut | None)
def me(user: users.User | None = Depends(optional_user)):
    """The signed-in user, or null for a guest."""
    return _out(user) if user else None

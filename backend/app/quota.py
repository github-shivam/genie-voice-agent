"""Who may ask how much.

The owner has no limits at all. The tester may ask TESTER_QUESTIONS_PER_HOUR questions in any 60
minutes (a question is one call to /api/chat or /api/chat/stream, counted when it arrives, so a
cancelled or failed one still counts), and is also held to the per-IP per-minute caps in
rate_limit.py. Speech calls are not counted against the hourly limit.

The hourly count is kept in memory, keyed by account id, so restarting the backend clears it. This
lives apart from rate_limit.py because it needs the signed-in user, and auth.py already imports
rate_limit.py.
"""

import math

from fastapi import APIRouter, Depends, HTTPException, Request

from . import users
from .auth import current_user
from .config import get_settings
from .rate_limit import RateLimiter, limit_chat, limit_requests
from .schemas import UsageOut

HOUR_SECS = 3600.0

router = APIRouter(prefix="/api/auth")

_hourly: RateLimiter | None = None


def _hourly_limiter() -> RateLimiter:
    global _hourly
    if _hourly is None:
        _hourly = RateLimiter(get_settings().tester_questions_per_hour, HOUR_SECS)
    return _hourly


def _key(user: users.User) -> str:
    return f"user:{user.id}"


def _limit_message(limit: int, wait_secs: int) -> str:
    minutes = max(1, math.ceil(wait_secs / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return (
        f"You've used your {limit} questions for this hour. "
        f"You can ask again in {minutes} {unit}."
    )


def chat_guard(request: Request) -> users.User:
    """For the chat routes: the signed-in user (401 when nobody is). The tester is held to the
    hourly limit (429 with Retry-After) and then the per-IP cap; the owner to nothing."""
    user = current_user(request)
    if user.role == users.OWNER:
        return user
    limiter = _hourly_limiter()
    key = _key(user)
    # Hourly limit first, but counted only once the per-IP cap has let the question through, so
    # a question refused for asking too fast does not use up an hourly one.
    if limiter.remaining(key) == 0:
        _over_the_hourly_limit(limiter, key)
    limit_chat(request)
    if not limiter.allow(key):  # another question took the last one in the meantime
        _over_the_hourly_limit(limiter, key)
    return user


def _over_the_hourly_limit(limiter: RateLimiter, key: str) -> None:
    wait = limiter.retry_after(key) or int(HOUR_SECS)
    raise HTTPException(429, _limit_message(limiter.limit, wait), headers={"Retry-After": str(wait)})


def speech_guard(request: Request) -> None:
    """For the speech routes: needs a signed-in user. The tester is held to the per-IP cap; the
    owner to nothing."""
    user = current_user(request)
    if user.role != users.OWNER:
        limit_requests(request)


@router.get("/usage", response_model=UsageOut)
def usage(user: users.User = Depends(current_user)):
    """How many questions the signed-in account has left this hour. All null for the owner.
    Reading it uses nothing up."""
    if user.role == users.OWNER:
        return UsageOut()
    limiter = _hourly_limiter()
    key = _key(user)
    return UsageOut(
        limit=limiter.limit,
        remaining=limiter.remaining(key),
        resets_in_secs=limiter.retry_after(key),
    )

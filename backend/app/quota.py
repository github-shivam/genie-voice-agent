"""Who may ask how much.

The owner has no limits at all. The tester may ask TESTER_QUESTIONS_PER_HOUR questions in any 60
minutes (a question is one call to /api/chat or /api/chat/stream, counted when it arrives, so a
cancelled or failed one still counts), and is also held to the per-IP per-minute caps in
rate_limit.py. Speech calls and the turn-taking model calls are not counted against the hourly
limit.

One exception: in voice mode, when the person pauses mid-sentence the browser may already have sent
the first half as a question. If they go on talking before any answer is heard, the browser abandons
that request and sends both halves as one question, marked as continuing the first (`continues`).
The first is then given back, so the merged question costs one, but only if this backend saw that
request abandoned before it had answered anything, and only within QUOTA_CONTINUATION_TTL_SECS. The
per-IP chat cap still counts both requests. The first may have used the tester's last question, and
the backend may not yet know it was abandoned when the merged one arrives, so a merged question is
let in one over the limit (never more) while the question it continues may still be given back. If
that one turns out to have been answered, both count, and the tester waits for two to free up.

The hourly count is kept in memory, keyed by account id, so restarting the backend clears it. This
lives apart from rate_limit.py because it needs the signed-in user, and auth.py already imports
rate_limit.py.
"""

import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException, Request

from . import users
from .auth import current_user
from .config import get_settings
from .rate_limit import RateLimiter, limit_chat, limit_requests, limit_turn_taking
from .schemas import REQUEST_ID, UsageOut

log = logging.getLogger("voice_ai_genie")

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


async def _continues(request: Request) -> str | None:
    """The request id the question says it continues (`continues` in the body), if it is one.
    FastAPI has already read the body, so this reads it from memory."""
    try:
        body = await request.json()
    except ValueError:
        return None
    value = body.get("continues") if isinstance(body, dict) else None
    return value if isinstance(value, str) and re.fullmatch(REQUEST_ID, value) else None


def chat_guard(request: Request, continues: str | None = Depends(_continues)) -> users.User:
    """For the chat routes: the signed-in user (401 when nobody is). The tester is held to the
    hourly limit (429 with Retry-After) and then the per-IP cap; the owner to nothing."""
    user = current_user(request)
    if user.role == users.OWNER:
        return user
    limiter = _hourly_limiter()
    key = _key(user)
    # A merged question may go one over the limit while the question it replaces may still be
    # given back (see above): that one may have used the last question.
    over = 1 if continues and continuations().replaceable(key, continues) else 0
    # Hourly limit first, but counted only once the per-IP cap has let the question through, so
    # a question refused for asking too fast does not use up an hourly one.
    if limiter.remaining(key, over) == 0:
        _over_the_hourly_limit(limiter, key)
    limit_chat(request)
    at = limiter.hit(key, over)
    if at is None:  # another question took the last one in the meantime
        _over_the_hourly_limit(limiter, key)
    request.state.question_counted_at = at  # so a merged question can give it back (see above)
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


def turn_taking_guard(request: Request) -> None:
    """For the turn-taking model calls voice mode makes at each pause: needs a signed-in user. The
    tester is held to their own per-IP cap; nothing counts against the hourly limit."""
    user = current_user(request)
    if user.role != users.OWNER:
        limit_turn_taking(request)


# --- giving back a question that a merge replaced ---------------------------------------------


@dataclass
class _Turn:
    counted_at: float  # the hourly limiter's timestamp for this question
    seen: float  # when this record was made, for expiry
    unanswered: bool = False  # the backend saw it abandoned before anything was answered
    continued: bool = False  # a later question said it continues this one
    done: bool = False  # given back already, or can no longer be


class Continuations:
    """Questions that may be given back because a merged question replaced them.

    A question is given back once both are known, in either order: the backend saw it abandoned
    before answering (`ended`), and a later question from the same account continues it
    (`continued`). Each is given back at most once."""

    def __init__(self, limiter: Callable[[], RateLimiter], ttl: float, clock=time.monotonic):
        self._limiter = limiter
        self.ttl = ttl
        self.clock = clock
        self._turns: dict[tuple[str, str], _Turn] = {}
        self._lock = threading.Lock()

    def _expire(self, now: float) -> None:
        for k in [k for k, t in self._turns.items() if now - t.seen >= self.ttl]:
            del self._turns[k]

    def started(self, key: str, request_id: str, counted_at: float) -> None:
        now = self.clock()
        with self._lock:
            self._expire(now)
            self._turns.setdefault((key, request_id), _Turn(counted_at, now))

    def replaceable(self, key: str, request_id: str) -> bool:
        """Whether this account's question `request_id` may still be given back to a question that
        continues it: recent, not known to be answered, and not continued already."""
        now = self.clock()
        with self._lock:
            self._expire(now)
            turn = self._turns.get((key, request_id))
            return turn is not None and not turn.done and not turn.continued

    def _settle(self, key: str, request_id: str, turn: _Turn) -> bool:
        if turn.done or not (turn.unanswered and turn.continued):
            return False
        turn.done = True
        given = self._limiter().refund(key, turn.counted_at)
        if given:
            log.info("A question replaced by its continuation was not counted")
        return given

    def ended(self, key: str, request_id: str, unanswered: bool) -> bool:
        with self._lock:
            turn = self._turns.get((key, request_id))
            if turn is None:
                return False
            if not unanswered:
                turn.done = True  # answered: it always counts
                return False
            turn.unanswered = True
            return self._settle(key, request_id, turn)

    def continued(self, key: str, request_id: str) -> bool:
        now = self.clock()
        with self._lock:
            self._expire(now)
            turn = self._turns.get((key, request_id))
            if turn is None:
                return False  # not this account's, unknown, counted elsewhere or too old
            turn.continued = True
            return self._settle(key, request_id, turn)


_continuations: Continuations | None = None


def continuations() -> Continuations:
    global _continuations
    if _continuations is None:
        _continuations = Continuations(_hourly_limiter, get_settings().quota_continuation_ttl_secs)
    return _continuations


def question_started(request: Request, user: users.User, request_id: str | None, continues: str | None) -> None:
    """Record a counted question so it can be given back, and give back the one it continues."""
    if user.role == users.OWNER:
        return
    at = getattr(request.state, "question_counted_at", None)
    if request_id and at is not None:
        continuations().started(_key(user), request_id, at)
    if continues and continues != request_id:
        continuations().continued(_key(user), continues)


def question_ended(user: users.User, request_id: str | None, unanswered: bool) -> None:
    """The question is over: `unanswered` if the browser abandoned it before any answer."""
    if user.role != users.OWNER and request_id:
        continuations().ended(_key(user), request_id, unanswered)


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

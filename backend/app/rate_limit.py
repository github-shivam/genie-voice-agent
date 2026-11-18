import math
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import HTTPException, Request

from .config import get_settings

WINDOW_SECS = 60.0


class RateLimiter:
    """In-memory sliding window, per key. Good enough for a single-process deployment."""

    def __init__(
        self, limit: int, window: float = WINDOW_SECS, clock: Callable[[], float] = time.monotonic
    ):
        self.limit = limit
        self.window = window
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _current(self, key: str, now: float) -> deque[float]:
        """The key's hits inside the window. Call with the lock held."""
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        return hits

    def allow(self, key: str) -> bool:
        """Count a hit and say yes, or say no (and count nothing) when the key is at its limit."""
        return self.hit(key) is not None

    def hit(self, key: str, over: int = 0) -> float | None:
        """Like `allow`, but returns when the hit was counted (for `refund`), or None. `over` lets
        the key go that many hits past its limit."""
        now = self.clock()
        with self._lock:
            hits = self._current(key, now)
            if len(hits) >= self.limit + over:
                return None
            hits.append(now)
            return now

    def refund(self, key: str, at: float) -> bool:
        """Take back the hit counted at `at`, if it is still in the window."""
        with self._lock:
            hits = self._hits.get(key)
            if not hits or at not in hits:
                return False
            hits.remove(at)
            return True

    def remaining(self, key: str, over: int = 0) -> int:
        """Hits the key may still make right now (`over` as in `hit`). Counts nothing."""
        with self._lock:
            return max(0, self.limit + over - len(self._current(key, self.clock())))

    def retry_after(self, key: str) -> int | None:
        """Whole seconds until a hit is free again: until the oldest hit in the window expires, or,
        when the key has gone over its limit, the one whose expiry brings it back under. None with
        no hits."""
        now = self.clock()
        with self._lock:
            hits = self._current(key, now)
            if not hits:
                return None
            freeing = hits[max(0, len(hits) - self.limit)]
            return max(1, math.ceil(freeing + self.window - now))


_limiter: RateLimiter | None = None
_auth_limiter: RateLimiter | None = None
_chat_limiter: RateLimiter | None = None


def _host(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def limit_requests(request: Request) -> None:
    """Per-IP cap for routes that spend ElevenLabs credits."""
    global _limiter
    if _limiter is None:
        _limiter = RateLimiter(get_settings().rate_limit_per_minute)
    if not _limiter.allow(_host(request)):
        raise HTTPException(429, "Too many requests. Please wait a moment and try again.")


def limit_chat(request: Request) -> None:
    """Per-IP cap for the chat routes. Each question makes several paid Bedrock calls (routing,
    retrieval, the answer, maybe a rewrite, and the talker for voice), so it has its own budget,
    separate from the speech endpoints a voice turn calls several times."""
    global _chat_limiter
    if _chat_limiter is None:
        _chat_limiter = RateLimiter(get_settings().chat_rate_limit_per_minute)
    if not _chat_limiter.allow(_host(request)):
        raise HTTPException(429, "Too many questions. Please wait a moment and try again.")


_turn_taking_limiter: RateLimiter | None = None


def limit_turn_taking(request: Request) -> None:
    """Per-IP cap for the small turn-taking model calls voice mode makes at each pause. They are
    frequent and cheap, so they have their own budget, apart from questions and speech."""
    global _turn_taking_limiter
    if _turn_taking_limiter is None:
        _turn_taking_limiter = RateLimiter(get_settings().turn_taking_rate_limit_per_minute)
    if not _turn_taking_limiter.allow(_host(request)):
        raise HTTPException(429, "Too many requests. Please wait a moment and try again.")


def limit_auth(request: Request) -> None:
    """FastAPI dependency for log-in, which guess-and-check attacks go through."""
    global _auth_limiter
    if _auth_limiter is None:
        _auth_limiter = RateLimiter(get_settings().auth_rate_limit_per_minute)
    if not _auth_limiter.allow(_host(request)):
        raise HTTPException(429, "Too many attempts. Please wait a minute and try again.")

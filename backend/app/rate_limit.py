import threading
import time
from collections import deque

from fastapi import HTTPException, Request

from .config import get_settings

WINDOW_SECS = 60.0


class RateLimiter:
    """In-memory sliding window, per key. Good enough for a single-process deployment."""

    def __init__(self, limit: int, window: float = WINDOW_SECS):
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True


_limiter: RateLimiter | None = None
_auth_limiter: RateLimiter | None = None
_chat_limiter: RateLimiter | None = None


def _host(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def limit_requests(request: Request) -> None:
    """FastAPI dependency for routes that spend ElevenLabs credits."""
    global _limiter
    if _limiter is None:
        _limiter = RateLimiter(get_settings().rate_limit_per_minute)
    if not _limiter.allow(_host(request)):
        raise HTTPException(429, "Too many requests. Please wait a moment and try again.")


def limit_chat(request: Request) -> None:
    """FastAPI dependency for the chat routes. Each question makes several paid Bedrock calls
    (routing, retrieval, the answer, maybe a rewrite, and the talker for voice), so it has its own
    budget, separate from the speech endpoints a voice turn calls several times."""
    global _chat_limiter
    if _chat_limiter is None:
        _chat_limiter = RateLimiter(get_settings().chat_rate_limit_per_minute)
    if not _chat_limiter.allow(_host(request)):
        raise HTTPException(429, "Too many questions. Please wait a moment and try again.")


def limit_auth(request: Request) -> None:
    """FastAPI dependency for sign-up and log-in, which guess-and-check attacks go through."""
    global _auth_limiter
    if _auth_limiter is None:
        _auth_limiter = RateLimiter(get_settings().auth_rate_limit_per_minute)
    if not _auth_limiter.allow(_host(request)):
        raise HTTPException(429, "Too many attempts. Please wait a minute and try again.")

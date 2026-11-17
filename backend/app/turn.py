"""State shared by the worker and the talking agent during one chat turn.

Both run at the same time for a voice turn. Exactly one of them gets to answer it: the worker
(the normal pipeline) or, for small talk, the talker. `claim` decides, so the loser's output is
dropped instead of arriving twice.

A turn is cancelled when the talker answers it, or when the browser abandons it (the person
interrupted, or closed the page, and the response stream was closed). The worker then stops at its
next checkpoint, including between the events of a streamed model response, whose stream is closed
so Bedrock stops generating. Only a call that is not streamed (the routing model, retrieval) runs
to its end, and its result is discarded.
"""

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable


class TurnCancelled(Exception):
    """The turn is over for the worker: the talker answered it on its own, or the browser abandoned
    it. Either way nobody is waiting for the worker's answer any more."""


class TurnState:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        # Every time in a turn is read from this one clock (tests pass a fake one), so the start,
        # the elapsed time and the talker's gaps between lines are all on the same timeline.
        self.clock = clock
        self.lock = threading.Lock()
        self.owner: str | None = None  # "worker" or "talker": who answers this turn
        self.cancelled = threading.Event()
        self.finished = threading.Event()  # the turn is over; background talking stops
        self.abandoned = threading.Event()  # the browser went away; nothing more is to be sent
        # Someone has started answering, or nobody is listening any more: a filler line waiting
        # for its moment need not wait.
        self.answered = threading.Event()
        self.started = clock()

    def claim(self, who: str) -> bool:
        """Take the turn if nobody has. True when `who` now owns it (or already did)."""
        with self.lock:
            if self.owner is None:
                self.owner = who
                self.answered.set()
                if who == "talker":
                    self.cancelled.set()
            return self.owner == who

    def abandon(self) -> None:
        """The browser closed the stream (a newer question, an interruption, a closed page). The
        worker stops at its next checkpoint and the talker stops talking."""
        self.abandoned.set()
        self.cancelled.set()
        self.finished.set()
        self.answered.set()

    def elapsed(self) -> float:
        """Seconds since the turn started."""
        return self.clock() - self.started

    def elapsed_ms(self) -> int:
        return int(self.elapsed() * 1000)


_is_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar("turn_cancelled", default=None)


@contextmanager
def cancellable(is_cancelled: Callable[[], bool]):
    """Within this block, `checkpoint()` raises TurnCancelled once `is_cancelled()` is true."""
    token = _is_cancelled.set(is_cancelled)
    try:
        yield
    finally:
        _is_cancelled.reset(token)


def checkpoint() -> None:
    """Called by the worker between steps. Does nothing outside `cancellable`."""
    is_cancelled = _is_cancelled.get()
    if is_cancelled is not None and is_cancelled():
        raise TurnCancelled

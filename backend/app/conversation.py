"""The earlier turns of the chat, so a follow-up such as "tell me more" can be understood.

The history only helps the model work out what a question refers to. Answers are still
built from the retrieved passages or the incident record, never from the history.
"""

import re
from contextlib import contextmanager
from contextvars import ContextVar

MAX_TURNS = 6
MAX_TURN_CHARS = 600
# The browser adds this to an answer the person talked over, so the model knows the rest was never
# heard. It goes after the cut-down answer and must survive the cut below.
INTERRUPTED_NOTE = "[The user interrupted this answer while it was being spoken.]"

_history: ContextVar[list[tuple[str, str]]] = ContextVar("conversation_history", default=[])
# Stops a turn from closing or faking the tags the prompts use to fence their input.
_TAG_RE = re.compile(r"</?\s*(?:conversation|passages|incident)\s*>", re.IGNORECASE)


def _shorten(role: str, text: str) -> str:
    """`text` cut to MAX_TURN_CHARS; an assistant turn keeps its interruption note after the cut."""
    if role == "assistant" and text.endswith(INTERRUPTED_NOTE):
        body = text[: -len(INTERRUPTED_NOTE)].rstrip()
        return f"{body[:MAX_TURN_CHARS].rstrip()}\n{INTERRUPTED_NOTE}"
    return text[:MAX_TURN_CHARS]


@contextmanager
def conversation(turns):
    """Within this block, `render()` describes `turns` (objects with `role` and `text`).

    Only the last few turns are kept, each cut to a sensible length.
    """
    kept: list[tuple[str, str]] = []
    for t in turns or []:
        text = _TAG_RE.sub("", t.text).strip()
        if text:
            kept.append((t.role, _shorten(t.role, text)))
    token = _history.set(kept[-MAX_TURNS:])
    try:
        yield
    finally:
        _history.reset(token)


def count() -> int:
    """How many turns `render()` will describe."""
    return len(_history.get())


def render() -> str:
    """The turns as "User: ..." / "Assistant: ..." lines, or "" when there are none."""
    return "\n".join(
        f"{'User' if role == 'user' else 'Assistant'}: {text}" for role, text in _history.get()
    )

"""The earlier turns of the chat, so a follow-up such as "tell me more" can be understood.

The history only helps the models work out what a question refers to. Answers are still built from
the retrieved passages or the incident record, never from the history (or its summary).

The browser sends its recent turns and the backend decides what the models see:
- The newest turns that fit HISTORY_TOKEN_BUDGET tokens, each at most HISTORY_TURN_TOKEN_LIMIT.
  Tokens are estimated from the length of the text (HISTORY_CHARS_PER_TOKEN); a turn that is too
  long is cut at a word, and the interruption note after it is kept.
- With HISTORY_SPOKEN_FOR_VOICE, an answer that was spoken in voice mode appears as what was said
  aloud, with a note when a longer written answer was shown as well.
- With HISTORY_SUMMARY_ENABLED, the turns that did not fit are folded into a short summary
  (summary.py), shown first and marked as reference only.
"""

import math
import re
from contextlib import contextmanager
from contextvars import ContextVar

from .config import get_settings

# The browser adds this to an answer the person talked over, so the model knows the rest was never
# heard. It goes after the cut-down answer and must survive the cut below.
INTERRUPTED_NOTE = "[The user interrupted this answer while it was being spoken.]"
# After a spoken answer that had a longer written version on screen.
DETAIL_NOTE = "[A longer written answer was shown on screen.]"
SUMMARY_LABEL = "Earlier in the conversation (a summary, for reference only)"
_NOTES = (INTERRUPTED_NOTE, DETAIL_NOTE)

_history: ContextVar[list[tuple[str, str]]] = ContextVar("conversation_history", default=[])
_summary: ContextVar[str] = ContextVar("conversation_summary", default="")
# Stops a turn from closing or faking the tags the prompts use to fence their input.
_TAG_RE = re.compile(r"</?\s*(?:conversation|passages|incident|already_said)\s*>", re.IGNORECASE)


def estimate_tokens(text: str) -> int:
    """About how many tokens `text` is, from its length."""
    return math.ceil(len(text) / get_settings().history_chars_per_token)


def _cut(text: str, tokens: int) -> str:
    """`text` cut at a word so it is at most `tokens` tokens."""
    if estimate_tokens(text) <= tokens:
        return text
    kept: list[str] = []
    length = 0
    for word in text.split():
        added = len(word) + (1 if kept else 0)
        if estimate_tokens("x" * (length + added)) > tokens:
            break
        kept.append(word)
        length += added
    return " ".join(kept)


def _without_notes(text: str) -> tuple[str, bool]:
    """`text` without the notes the browser adds, and whether it was marked as interrupted."""
    interrupted = INTERRUPTED_NOTE in text
    for note in _NOTES:
        text = text.replace(note, "")
    return text.strip(), interrupted


def _turn_text(turn, spoken_for_voice: bool) -> str:
    """What the models see of one turn. Only an assistant turn can carry notes: in a user turn they
    are removed, so a person cannot pass off text as one."""
    limit = get_settings().history_turn_token_limit
    if turn.role == "user":
        text, _ = _without_notes(_TAG_RE.sub("", turn.text))
        return _cut(text, limit)
    use_spoken = spoken_for_voice and bool((turn.spoken or "").strip())
    raw = turn.spoken if use_spoken else turn.text
    body, interrupted = _without_notes(_TAG_RE.sub("", raw))
    interrupted = interrupted or INTERRUPTED_NOTE in turn.text
    if not body:
        return ""
    notes = [DETAIL_NOTE] if use_spoken and turn.detail else []
    if interrupted:
        notes.append(INTERRUPTED_NOTE)
    body = _cut(body, max(1, limit - sum(estimate_tokens(n) for n in notes)))
    return "\n".join([body, *notes])


def _line(role: str, text: str) -> str:
    return f"{'User' if role == 'user' else 'Assistant'}: {text}"


def fit(turns: list[tuple[str, str]], budget: int) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(older, recent): the newest turns whose lines fit `budget` tokens, and those before them."""
    total = 0
    start = len(turns)
    for i in range(len(turns) - 1, -1, -1):
        tokens = estimate_tokens(_line(*turns[i]))
        if total + tokens > budget:
            break
        total += tokens
        start = i
    return turns[:start], turns[start:]


@contextmanager
def conversation(turns, *, summarize: bool = True):
    """Within this block, `render()` describes `turns` (objects with `role`, `text`, the browser's
    `id` if it sent one and, for a spoken answer, `spoken` and `detail`), kept to the token budget.

    With `summarize=False` the turns that do not fit are dropped and no summary is looked up or
    started. The turn-taking calls use this: they need only the recent turns, run at every pause and
    are not counted against the question quota, so they must not add summary model calls."""
    s = get_settings()
    kept: list[tuple[str, str]] = []
    ids: list[str | None] = []
    for t in turns or []:
        text = _turn_text(t, s.history_spoken_for_voice)
        if text:
            kept.append((t.role, text))
            ids.append(getattr(t, "id", None))
    older, recent = fit(kept, s.history_token_budget)
    summary = ""
    if older and summarize and s.history_summary_enabled:
        from . import summary as summaries  # summary.py uses the model client; keep this module light

        summary = summaries.for_turns(older, ids[: len(older)])
    token = _history.set(recent)
    summary_token = _summary.set(summary)
    try:
        yield
    finally:
        _summary.reset(summary_token)
        _history.reset(token)


def count() -> int:
    """How many turns `render()` will describe (the summary not included)."""
    return len(_history.get())


def render() -> str:
    """The turns as "User: ..." / "Assistant: ..." lines, after the summary of earlier turns if
    there is one, or "" when there is nothing."""
    lines = [f"{SUMMARY_LABEL}: {_summary.get()}"] if _summary.get() else []
    lines += [_line(role, text) for role, text in _history.get()]
    return "\n".join(lines)

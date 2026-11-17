import re
from typing import Callable

from . import turn
from .config import get_settings
from .spoken_line import check_spoken_line


def word_count(text: str) -> int:
    return len(text.split())


def truncate_to_sentences(text: str, limit: int) -> str:
    """Last-resort cut: keep whole sentences that fit within `limit` words."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    kept: list[str] = []
    total = 0
    for s in sentences:
        n = word_count(s)
        if total + n > limit:
            break
        kept.append(s)
        total += n
    if kept:
        return " ".join(kept)
    # Even the first sentence is too long: cut words and end cleanly.
    return " ".join(text.split()[:limit]).rstrip(",;:") + "."


def with_follow_up(spoken: str, follow_up: str, limit: int) -> str:
    """`spoken` with the model's follow-up offer after it, when the offer passes the line checks
    (at most SPOKEN_FOLLOW_UP_MAX_WORDS, no markdown, no digits) and the whole stays within `limit`.
    Otherwise `spoken` alone: the answer is never cut to make room for an offer."""
    offer = check_spoken_line(follow_up, max_words=get_settings().spoken_follow_up_max_words)
    spoken = spoken.strip()
    if not offer or not spoken or word_count(spoken) + word_count(offer) > limit:
        return spoken
    return f"{spoken} {offer}"


def enforce_word_cap(spoken: str, limit: int, shorten: Callable[[str, int], str]) -> str:
    """Return a spoken answer of at most `limit` words.

    First try asking the model to rewrite it shorter (keeps it complete);
    fall back to cutting at a sentence boundary.
    """
    if word_count(spoken) <= limit:
        return spoken
    turn.checkpoint()  # a rewrite is a model call: not worth making for an abandoned turn
    try:
        rewritten = shorten(spoken, limit)
    except Exception:
        rewritten = ""
    if rewritten and word_count(rewritten) <= limit:
        return rewritten
    return truncate_to_sentences(rewritten or spoken, limit)

import re
from typing import Callable

from . import turn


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

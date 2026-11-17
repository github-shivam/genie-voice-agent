"""The check every model-written line other than the grounded answer must pass before it is said:
the acknowledgement, a follow-up offer, a small-talk reply. It is driven by config, not by patterns.
"""

from . import personalize
from .config import get_settings


def check_spoken_line(
    text: str,
    max_words: int | None = None,
    name: str = "",
    name_allowed: bool = False,
) -> str:
    """`text` if it is safe to say as a line of its own, else "".

    It must be one short plain line (at most `max_words`, by default SPOKEN_LINE_MAX_WORDS) with none
    of SPOKEN_LINE_FORBIDDEN_CHARS and no digits, because it must not carry details: a number could
    be a fact nothing looked up. The person's name may appear once, and only when `name_allowed`;
    the model may have picked it up from the conversation otherwise.
    """
    s = get_settings()
    limit = s.spoken_line_max_words if max_words is None else max_words
    text = " ".join(str(text or "").split())
    if not text or len(text.split()) > limit or any(ch.isdigit() for ch in text):
        return ""
    if any(ch in text for ch in s.spoken_line_forbidden_chars):
        return ""
    count = personalize.mentions(text, name)
    if count > 1 or (count == 1 and not name_allowed):
        return ""
    return text

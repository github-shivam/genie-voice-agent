"""Using the person's name, and greeting them for the time of day.

When to say the name is decided here, in code, not left to a model: a person who is called by
name in every sentence finds it grating. The name is only a form of address. It is added to
fixed lines (greetings, thanks, apologies, "which one do you mean?") and, when allowed, to the
short acknowledgement, and it is never given to the models that write answers.

An `Address` lives for one request. `take(moment)` hands out the name only if that kind of
moment is due again (see COOLDOWNS) and it has not been used yet in this turn.
"""

import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from .prompts import (
    APOLOGY_PREFIX,
    CHAT_REPLIES,
    FAREWELLS,
    GOODBYE_REPLY,
    HELLO_REPLY,
    SESSION_GREETING,
    THANKS_REPLY_NAMED,
)

# How many questions must have passed since the name was last said before this kind of moment
# says it again. 0 means every time: greeting and saying goodbye are where a name belongs.
COOLDOWNS = {
    "greeting": 0,
    "goodbye": 0,
    "thanks": 2,
    "apology": 3,
    "clarify": 3,
    "filler": 5,  # the acknowledgement and "still working" lines
}
# `since_name` when the client does not say: the name has not been used lately.
NEVER_USED = 99


def part_of_day(hour: int | None) -> str:
    """morning (5 to 11), afternoon (12 to 16) or evening (17 to 4). Without an hour from the
    browser, the server's own clock is used."""
    if hour is None:
        hour = datetime.now().hour
    if 5 <= hour <= 11:
        return "morning"
    if 12 <= hour <= 16:
        return "afternoon"
    return "evening"


def mentions(text: str, name: str) -> int:
    """How many times `name` appears in `text` as a whole word, ignoring case."""
    if not name:
        return 0
    return len(re.findall(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.IGNORECASE))


class Address:
    """The name (or none) and whether it may be used right now."""

    def __init__(self, name: str | None = None, since_name: int = NEVER_USED, hour: int | None = None):
        self.name = (name or "").strip()
        self.since_name = since_name
        self.hour = hour
        self._used = False
        self._lock = threading.Lock()

    @property
    def part(self) -> str:
        return part_of_day(self.hour)

    def take(self, moment: str) -> str:
        """The name, if a line of this kind may use it now (and none has this turn), else "".
        Taking it reserves it for this turn; `give_back` releases it if the line was not said."""
        if not self.name:
            return ""
        with self._lock:
            if self._used or self.since_name < COOLDOWNS[moment]:
                return ""
            self._used = True
            return self.name

    def give_back(self) -> None:
        with self._lock:
            self._used = False


_current: ContextVar[Address | None] = ContextVar("address", default=None)


@contextmanager
def use(address: Address):
    """Within this block, `current()` is `address`. Threads started with a copied context
    (the talker) see it too."""
    token = _current.set(address)
    try:
        yield address
    finally:
        _current.reset(token)


def current() -> Address:
    """The address for this request; no name outside one."""
    return _current.get() or Address()


def _name_part(name: str) -> str:
    return f", {name}" if name else ""


def session_greeting(address: Address) -> str:
    """What Genie says when a voice conversation opens."""
    return SESSION_GREETING.format(part=address.part, name_part=_name_part(address.take("greeting")))


def hello_reply(address: Address) -> str:
    return HELLO_REPLY.format(part=address.part, name_part=_name_part(address.take("greeting")))


def goodbye_reply(address: Address) -> str:
    return GOODBYE_REPLY.format(
        farewell=FAREWELLS[address.part], name_part=_name_part(address.take("goodbye"))
    )


def thanks_reply(address: Address) -> str:
    name = address.take("thanks")
    return THANKS_REPLY_NAMED.format(name=name) if name else CHAT_REPLIES["thanks"]


def apologize(*texts: str) -> list[str]:
    """The same apology lines, each opened with "Sorry, <name>." when that is due. The name is
    taken once, so all the lines (what is shown and what is spoken) agree."""
    name = current().take("apology")
    if not name:
        return list(texts)
    return [APOLOGY_PREFIX.format(name=name) + t for t in texts]


def addressed(text: str, moment: str, address: Address | None = None) -> str:
    """`text` with ", <name>" added before its closing punctuation when that is due."""
    name = (address or current()).take(moment)
    if not name:
        return text
    stripped = text.rstrip(".?!")
    return f"{stripped}, {name}{text[len(stripped):]}"

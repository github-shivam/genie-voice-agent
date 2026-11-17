"""The talking agent: keeps a spoken conversation alive while the worker does the real work.

For a voice turn it runs next to the worker (`pipeline.run_chat`) and does three things:
- says a short acknowledgement right away ("Sure, let me check on that"),
- answers small talk itself (hello, thanks, "what can you do?") and replays the last answer,
- narrates long waits ("Still working on it").
It never states a fact. A small model only classifies the message and writes the acknowledgement,
which is checked before use; every other line is canned text or a template. The answer itself
always comes from the worker, so it stays grounded in the knowledge base or the incident record.
"""

import hashlib
import logging
import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable

from . import actions, conversation, personalize
from .config import get_settings
from .llm import _client
from .prompts import (
    CANNED_ACKS,
    CANNED_ACKS_NAMED,
    CHAT_REPLIES,
    NARRATION,
    SUBMIT_TALK_TOOL,
    TALKER_SYSTEM_PROMPT,
    WAITING_LINE_NAMED,
    WAITING_LINES,
)
from .schemas import ChatResponse
from .turn import TurnState

log = logging.getLogger("voice_ai_genie")

CATEGORIES = ("greeting", "thanks", "goodbye", "capabilities", "repeat", "action_reply", "question")
# Messages the worker (the agent) answers; the talker only acknowledges them.
WORKER_CATEGORIES = ("question", "action_reply")
# Narration: at most this many progress lines, never closer together than MIN_GAP_SECS.
MAX_PROGRESS_LINES = 2
MIN_GAP_SECS = 4.0
# "Still working" lines at these seconds into the turn.
WAITING_AT_SECS = (6.0, 12.0)


class WorkerLatency:
    """How long recent answers took to start (ms), in memory, for this backend instance."""

    def __init__(self, size: int):
        self._times: deque[float] = deque(maxlen=max(1, size))
        self._lock = threading.Lock()

    def record(self, ms: float) -> None:
        with self._lock:
            self._times.append(ms)

    def expected(self, percentile: float, min_samples: int) -> float | None:
        """The `percentile` of the recent times, or None with fewer than `min_samples`."""
        with self._lock:
            times = sorted(self._times)
        if not times or len(times) < max(1, min_samples):
            return None
        rank = min(len(times) - 1, max(0, round(percentile / 100 * (len(times) - 1))))
        return times[rank]


_latency: WorkerLatency | None = None


def worker_latency() -> WorkerLatency:
    global _latency
    if _latency is None:
        _latency = WorkerLatency(get_settings().talker_latency_window)
    return _latency


@dataclass
class TalkerTurn:
    category: str
    ack: str = ""


def classify_turn(
    question: str, previous_incident: str | None = None, name: str = ""
) -> TalkerTurn | None:
    """The model's reading of the message, or None if it is off or gave nothing usable.

    `name` is given only when the acknowledgement may address the person by name.

    Raises the usual boto errors if the call fails; `Talker.run` falls back to canned lines.
    """
    model_id = get_settings().talker_model_id
    if not model_id:
        return None
    user_text = f"Previous incident discussed: {previous_incident or 'none'}\n\n"
    if waiting := actions.pending():
        user_text += f"A change is waiting for the user's confirmation: {actions.describe(waiting)}\n\n"
    if name:
        user_text += (
            f"The user's name is {name}. In the acknowledgement you may say it once, but only "
            "where it sounds natural; leaving it out is fine.\n\n"
        )
    if history := conversation.render():
        user_text += f"Conversation so far:\n{history}\n\n"
    user_text += f"Message: {question}"
    resp = _client().converse(
        modelId=model_id,
        system=[{"text": TALKER_SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": [{"text": user_text}]}],
        toolConfig={"tools": [SUBMIT_TALK_TOOL], "toolChoice": {"tool": {"name": "talk"}}},
        # No temperature: Claude 5 models reject it. The forced tool call keeps the output structured.
        inferenceConfig={"maxTokens": 120},
    )
    for block in resp["output"]["message"]["content"]:
        tool = block.get("toolUse")
        if tool and tool["name"] == "talk":
            data = tool["input"]
            category = data.get("category")
            if category not in CATEGORIES:
                return None
            return TalkerTurn(category=category, ack=str(data.get("ack") or ""))
    return None


def check_spoken_line(
    text: str,
    max_words: int | None = None,
    name: str = "",
    name_allowed: bool = False,
) -> str:
    """`text` if it is safe to say as a line of its own, else "".

    Used for every line a model writes that is not the grounded answer itself. It must be one short
    plain line (at most `max_words`, by default SPOKEN_LINE_MAX_WORDS) with none of
    SPOKEN_LINE_FORBIDDEN_CHARS and no digits, because it must not carry details: a number could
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


def clean_ack(text: str, name: str = "", name_allowed: bool = False) -> str:
    """The model's acknowledgement if it is safe to say, else "" (see `check_spoken_line`). It is
    spoken before anything has been looked up, so it must not carry details."""
    return check_spoken_line(text, name=name, name_allowed=name_allowed)


def _pick(options: tuple[str, ...], seed: str) -> str:
    return options[int(hashlib.md5(seed.encode()).hexdigest(), 16) % len(options)]


def canned_ack(question: str, name: str = "") -> str:
    if name:
        return _pick(CANNED_ACKS_NAMED, question).format(name=name)
    return _pick(CANNED_ACKS, question)


def chat_response(category: str, address: personalize.Address | None = None) -> ChatResponse:
    """The finished response for a turn the talker handled itself. Greetings and goodbyes
    follow the time of day, and any of them may address the person by name when that is due."""
    if category == "repeat":
        return ChatResponse(
            answer="", spoken="", grounded=False, sources=[], kind="chat", repeat=True
        )
    address = address or personalize.current()
    text = {
        "greeting": personalize.hello_reply,
        "goodbye": personalize.goodbye_reply,
        "thanks": personalize.thanks_reply,
        "capabilities": lambda _: CHAT_REPLIES["capabilities"],
    }[category](address)
    return ChatResponse(answer=text, spoken=text, grounded=False, sources=[], kind="chat")


class Talker:
    """One per voice turn. `emit` receives the stream events (it must not block)."""

    def __init__(
        self,
        state: TurnState,
        emit: Callable[[dict], None],
        address: personalize.Address | None = None,
    ):
        self.state = state
        self.emit = emit
        self.address = address or personalize.current()
        self._last_said = self.clock()  # when the turn started or the talker last spoke
        self._progress_lines = 0

    def clock(self) -> float:
        """The turn's clock, so the gaps between lines and the time since the turn started can
        never disagree."""
        return self.state.clock()

    def _say(self, kind: str, text: str) -> bool:
        """Emit a line unless the turn already has an answer. Returns whether it was sent."""
        with self.state.lock:
            if self.state.owner is not None or self.state.abandoned.is_set():
                return False
            self.emit({"type": "say", "kind": kind, "text": text})
            self._last_said = self.clock()
        log.info("Talker said (%s) after %d ms: %r", kind, self.state.elapsed_ms(), text)
        return True

    def _take_over(self, category: str) -> None:
        """Answer the turn ourselves: small talk or a repeat. The worker is cancelled."""
        if self.state.abandoned.is_set() or not self.state.claim("talker"):
            return  # nobody is listening, or the worker answered first
        response = chat_response(category, self.address)
        if response.spoken:
            self.emit({"type": "say", "kind": "chat", "text": response.spoken})
        self.emit({"type": "done", "response": response.model_dump()})
        log.info("Talker handled %r after %d ms", category, self.state.elapsed_ms())

    def progress(self, code: str) -> None:
        """Called by the worker at milestones. Spoken only if the wait is already long."""
        text = NARRATION.get(code)
        if not text or self._progress_lines >= MAX_PROGRESS_LINES:
            return
        if self.clock() - self._last_said < MIN_GAP_SECS:
            return
        if self._say("progress", text):
            self._progress_lines += 1

    def _wait_and_reassure(self) -> None:
        """Say a "still working" line at each threshold while the turn is still open."""
        for i, at in enumerate(WAITING_AT_SECS):
            if self.state.owner is not None or self.state.abandoned.is_set():
                return
            remaining = at - self.state.elapsed()
            # Waiting itself is real time (an Event); a fake clock only decides how long.
            if remaining > 0 and self.state.finished.wait(remaining):
                return
            if self.state.owner is not None:
                return
            if self.clock() - self._last_said >= MIN_GAP_SECS - 1:
                line = WAITING_LINES[min(i, len(WAITING_LINES) - 1)]
                name = self.address.take("filler") if i > 0 else ""
                if name:
                    line = WAITING_LINE_NAMED.format(name=name)
                if not self._say("waiting", line) and name:
                    self.address.give_back()

    def run(self, question: str, previous_incident: str | None) -> None:
        """Thread body. Never raises: a talker failure must not affect the answer."""
        try:
            if self.state.abandoned.is_set():
                return
            # Reserve the name for the acknowledgement if it is due; given back if not said.
            name = self.address.take("filler")
            try:
                turn = classify_turn(question, previous_incident, name)
            except Exception as e:  # any model failure means falling back to a canned line
                log.warning("Talker model failed, using a canned acknowledgement: %s", e)
                turn = None

            if turn and turn.category == "repeat" and conversation.count() == 0:
                turn = TalkerTurn("question")  # nothing to repeat yet
            # While a change waits for confirmation, only the agent may judge the reply: a "yes,
            # thanks" answered here as small talk would cancel the agent and leave it unconfirmed.
            # Replaying the last answer says nothing new, so it is still handled here.
            if turn and turn.category not in ("repeat", *WORKER_CATEGORIES) and actions.pending():
                turn = TalkerTurn("action_reply", turn.ack)
            if turn and turn.category not in WORKER_CATEGORIES:
                if name:
                    self.address.give_back()
                self._take_over(turn.category)
                return

            ack = clean_ack(turn.ack, self.address.name, bool(name)) if turn else ""
            ack = ack or canned_ack(question, name)
            said = False
            if self._ack_is_due():
                said = self._say("ack", ack)
            if name and not (said and personalize.mentions(ack, name)):
                self.address.give_back()  # the name was not actually said, so it is still due
            self._wait_and_reassure()
        except Exception:
            log.exception("Talker failed")

    def _ack_is_due(self) -> bool:
        """Whether to say the acknowledgement now that it is ready. It is held until
        TALKER_ACK_AFTER_MS into the turn and dropped if the answer started meanwhile, skipped when
        recent answers have been faster than that, and dropped once it is too late to sound like a
        reaction. `_say` drops it too if the answer has started."""
        s = get_settings()
        gate = s.talker_ack_after_ms / 1000
        if s.talker_ack_adaptive and gate > 0:
            expected = worker_latency().expected(
                s.talker_latency_percentile, s.talker_latency_min_samples
            )
            if expected is not None and expected < s.talker_ack_after_ms:
                log.info("Talker skipped the acknowledgement: answers lately start after %d ms", expected)
                return False
        remaining = gate - self.state.elapsed()
        # Waiting is real time (an Event); a fake clock only decides how long.
        if remaining > 0 and self.state.answered.wait(remaining):
            return False  # the answer started first (or nobody is listening any more)
        return self.state.elapsed() * 1000 <= s.talker_ack_max_delay_ms

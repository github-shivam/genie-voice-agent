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

from . import actions, capabilities, conversation, personalize
from .config import get_settings
from .llm import _client
from .prompts import (
    CANNED_ACKS,
    CANNED_ACKS_NAMED,
    NARRATION,
    TALKER_SYSTEM_PROMPT,
    WAITING_LINE_NAMED,
    WAITING_LINES,
    talk_tool,
    talker_system_prompt,
)
from .schemas import ChatResponse
from .spoken_line import check_spoken_line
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
    reply: str = ""  # the model's small-talk reply, not yet checked (TALKER_REPLIES_ENABLED)


def classify_turn(
    question: str, previous_incident: str | None = None, name: str = ""
) -> TalkerTurn | None:
    """The model's reading of the message, or None if it is off or gave nothing usable.

    `name` is given only when the acknowledgement may address the person by name.

    Raises the usual boto errors if the call fails; `Talker.run` falls back to canned lines.
    """
    s = get_settings()
    model_id = s.talker_model_id
    if not model_id:
        return None
    replies = s.talker_replies_enabled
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
    if replies:
        system = talker_system_prompt(
            capabilities.for_talker(), s.talker_reply_max_words, personalize.current().part
        )
    else:
        system = TALKER_SYSTEM_PROMPT
    resp = _client().converse(
        modelId=model_id,
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": user_text}]}],
        toolConfig={"tools": [talk_tool(replies)], "toolChoice": {"tool": {"name": "talk"}}},
        # No temperature: Claude 5 models reject it. The forced tool call keeps the output structured.
        inferenceConfig={"maxTokens": s.talker_max_tokens},
    )
    for block in resp["output"]["message"]["content"]:
        tool = block.get("toolUse")
        if tool and tool["name"] == "talk":
            data = tool["input"]
            category = data.get("category")
            if category not in CATEGORIES:
                return None
            reply = str(data.get("reply") or "") if replies else ""
            return TalkerTurn(category=category, ack=str(data.get("ack") or ""), reply=reply)
    return None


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


# Which personalization moment each kind of small talk is (personalize.COOLDOWNS); "what can you
# do?" is not a moment for the name.
REPLY_MOMENTS = {"greeting": "greeting", "goodbye": "goodbye", "thanks": "thanks", "capabilities": None}


def check_reply(text: str, name: str = "") -> str:
    """The model's small-talk reply if it is safe to say, else "": the line checks, up to
    TALKER_REPLY_MAX_WORDS, and without the person's name (personalize.py adds that)."""
    return check_spoken_line(text, max_words=get_settings().talker_reply_max_words, name=name)


def chat_response(
    category: str, address: personalize.Address | None = None, reply: str = ""
) -> ChatResponse:
    """The finished response for a turn the talker handled itself: `reply` (the model's, already
    checked) or the fixed line. Greetings and goodbyes follow the time of day, and any of them may
    address the person by name when that is due; personalize.py decides, never the model."""
    if category == "repeat":
        return ChatResponse(
            answer="", spoken="", grounded=False, sources=[], kind="chat", repeat=True
        )
    address = address or personalize.current()
    if reply:
        moment = REPLY_MOMENTS[category]
        text = personalize.addressed(reply, moment, address) if moment else reply
    else:
        text = {
            "greeting": personalize.hello_reply,
            "goodbye": personalize.goodbye_reply,
            "thanks": personalize.thanks_reply,
            # Built from the tool registry, so a new tool is part of it.
            "capabilities": lambda _: capabilities.reply(),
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

    def _take_over(self, category: str, reply: str = "") -> None:
        """Answer the turn ourselves: small talk or a repeat. The worker is cancelled."""
        if self.state.abandoned.is_set() or not self.state.claim("talker"):
            return  # nobody is listening, or the worker answered first
        response = chat_response(category, self.address, reply)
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
                reply = ""
                if turn.reply and turn.category != "repeat":
                    reply = check_reply(turn.reply, self.address.name)
                    if not reply:
                        log.info("Talker's reply failed the checks, using the fixed line")
                self._take_over(turn.category, reply)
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

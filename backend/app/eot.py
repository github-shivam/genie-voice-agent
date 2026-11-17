"""Semantic end of turn: has the person finished speaking, or only paused?

Scribe's own pause detection ends a turn after a fixed silence, so a person who stops to think
mid-sentence has the first half sent as a question. In voice mode the browser instead asks
`/api/voice/end-of-turn` once the words it hears stop changing, and waits for a pause that fits the
answer: short when the person has most likely finished, long when they are mid-thought.

The judgement is a probability from an `EndOfTurnDetector`. The one used here is a small model with a
forced tool call (`ModelEndOfTurnDetector`); another implementation (a dedicated turn-detection
model, say) only needs `predict`. No words are matched anywhere: what the person means is the
model's judgement, and how long to wait follows from the probability and the settings.

If the detector is off, slow or fails, the browser uses the fixed pause (EOT_FALLBACK_SILENCE_MS).
"""

import logging
import time
from typing import Callable, Protocol

from botocore.exceptions import BotoCoreError, ClientError

from . import llm
from .config import Settings, get_settings
from .prompts import END_OF_TURN_TOOL, EOT_SYSTEM_PROMPT, RELATION_SYSTEM_PROMPT, RELATION_TOOL

log = logging.getLogger("voice_ai_genie")


class EndOfTurnDetector(Protocol):
    def predict(self, partial: str, history: str) -> float | None:
        """The probability (0 to 1) that the person has finished their turn, given what has been
        heard so far and the conversation before it ("User: ..." lines), or None if unknown."""


def _tool_input(resp: dict, name: str) -> dict | None:
    for block in resp["output"]["message"]["content"]:
        tool = block.get("toolUse")
        if tool and tool.get("name") == name and isinstance(tool.get("input"), dict):
            return tool["input"]
    return None


class ModelEndOfTurnDetector:
    """A small model's judgement, as {complete, confidence} from a forced tool call."""

    def __init__(self, model_id: str, max_tokens: int, client: Callable | None = None):
        self.model_id = model_id
        self.max_tokens = max_tokens
        self.client = client or (lambda: llm._client())

    def predict(self, partial: str, history: str) -> float | None:
        text = f"Conversation so far:\n{history}\n\n" if history else ""
        text += f"The user's current turn so far: {partial}"
        name = END_OF_TURN_TOOL["toolSpec"]["name"]
        resp = self.client().converse(
            modelId=self.model_id,
            system=[{"text": EOT_SYSTEM_PROMPT}],
            messages=[{"role": "user", "content": [{"text": text}]}],
            toolConfig={"tools": [END_OF_TURN_TOOL], "toolChoice": {"tool": {"name": name}}},
            # No temperature: Claude 5 models reject it.
            inferenceConfig={"maxTokens": self.max_tokens},
        )
        data = _tool_input(resp, name)
        if data is None or not isinstance(data.get("complete"), bool):
            return None
        try:
            confidence = min(1.0, max(0.0, float(data.get("confidence"))))
        except (TypeError, ValueError):
            return None
        return confidence if data["complete"] else 1.0 - confidence


def detector(s: Settings | None = None) -> EndOfTurnDetector | None:
    """The configured detector, or None when end-of-turn detection is off."""
    s = s or get_settings()
    model_id = s.eot_model_id or s.talker_model_id
    if not (s.eot_enabled and model_id):
        return None
    return ModelEndOfTurnDetector(model_id, s.eot_max_tokens)


def wait_ms(probability: float | None, s: Settings | None = None) -> int:
    """How long a pause to wait for before sending the turn.

    At or above EOT_COMPLETE_THRESHOLD the shortest pause; below it, longer the less likely the
    person has finished, up to the longest at probability 0. Unknown: the fixed pause."""
    s = s or get_settings()
    if probability is None:
        return s.eot_fallback_silence_ms
    lo, hi = s.eot_min_silence_ms, max(s.eot_min_silence_ms, s.eot_max_silence_ms)
    threshold = s.eot_complete_threshold
    if threshold <= 0 or probability >= threshold:
        return lo
    return round(hi - (probability / threshold) * (hi - lo))


RELATIONS = ("continuation", "new_question", "cancel")


def relation_model(s: Settings | None = None) -> str:
    """The model that judges a remark made while Genie works, or "" when that is off."""
    s = s or get_settings()
    return (s.voice_relation_model_id or s.talker_model_id) if s.voice_relation_enabled else ""


def classify_relation(previous: str, utterance: str, history: str, client: Callable | None = None) -> str | None:
    """How `utterance`, said while Genie works on `previous`, relates to it: one of RELATIONS, or
    None when the model is off or gave nothing usable. Raises the usual boto errors."""
    s = get_settings()
    model_id = relation_model(s)
    if not model_id:
        return None
    text = f"Conversation before the question:\n{history}\n\n" if history else ""
    text += f"Question being worked on: {previous}\nWhat the user just said: {utterance}"
    name = RELATION_TOOL["toolSpec"]["name"]
    resp = (client or llm._client)().converse(
        modelId=model_id,
        system=[{"text": RELATION_SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": [{"text": text}]}],
        toolConfig={"tools": [RELATION_TOOL], "toolChoice": {"tool": {"name": name}}},
        # No temperature: Claude 5 models reject it.
        inferenceConfig={"maxTokens": s.voice_relation_max_tokens},
    )
    data = _tool_input(resp, name)
    relation = data.get("relation") if data else None
    return relation if relation in RELATIONS else None


def relation(previous: str, utterance: str, history: str) -> str | None:
    """`classify_relation`, never raising: None when off or failed (the caller treats it as a new
    question, as before)."""
    started = time.monotonic()
    try:
        got = classify_relation(previous, utterance, history)
    except (BotoCoreError, ClientError) as e:
        log.warning("Relation model failed, treating it as a new question: %s", e)
        return None
    except Exception:
        log.exception("Relation model failed, treating it as a new question")
        return None
    log.info("Remark while working: %s in %d ms", got or "unknown", (time.monotonic() - started) * 1000)
    return got


def predict(partial: str, history: str, d: EndOfTurnDetector | None = None) -> float | None:
    """The detector's probability, or None if it is off or failed. Never raises."""
    d = d if d is not None else detector()
    if d is None:
        return None
    started = time.monotonic()
    try:
        p = d.predict(partial, history)
    except (BotoCoreError, ClientError) as e:
        log.warning("End-of-turn model failed, using the fixed pause: %s", e)
        return None
    except Exception:
        log.exception("End-of-turn detector failed, using the fixed pause")
        return None
    log.info(
        "End of turn: p=%s in %d ms",
        "none" if p is None else f"{p:.2f}",
        (time.monotonic() - started) * 1000,
    )
    return p

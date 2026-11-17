import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

import boto3

from . import conversation, turn
from .config import get_settings
from .json_stream import scan_object, scan_string_arrays
from .kb import Chunk
from .prompts import (
    SHORTEN_PROMPT,
    answer_system_prompt,
    answer_tool,
    incident_system_prompt,
    incident_tool,
)
from .voice_limit import with_follow_up, word_count

log = logging.getLogger("voice_ai_genie")

# Receives ("spoken", full spoken text) once, then ("answer", next piece of text) as the
# reading answer is written. ("progress", code) says which step the pipeline has reached.
# With sentence streaming, ("spoken_part", sentence) is sent for each finished sentence of the
# spoken answer instead of the single "spoken".
Listener = Callable[[str, str], None]
_listener: ContextVar[Listener | None] = ContextVar("llm_listener", default=None)
_sentences: ContextVar[bool] = ContextVar("llm_sentences", default=False)


def notify(kind: str, text: str) -> None:
    """Tell the listener, if there is one, about something that is not part of the answer."""
    listener = _listener.get()
    if listener is not None:
        listener(kind, text)


@contextmanager
def listening(listener: Listener, sentences: bool = False):
    """Within this block, `answer` and `incident_answer` stream from the model and report
    progress to `listener` before they return. Callers get the same return values.

    With `sentences`, the spoken answer is reported a sentence at a time ("spoken_part"), as each
    is finished. The `spoken` they then return is exactly those sentences joined, since they have
    already been spoken and can no longer be rewritten."""
    token = _listener.set(listener)
    sentences_token = _sentences.set(sentences)
    try:
        yield
    finally:
        _sentences.reset(sentences_token)
        _listener.reset(token)


@dataclass
class LlmAnswer:
    found: bool
    answer: str
    spoken: str
    # The model's offer of a next step, not yet checked (see voice_limit.with_follow_up). Empty when
    # it was already added to `spoken` while streaming.
    follow_up: str = ""


@lru_cache
def _client():
    return boto3.client("bedrock-runtime", region_name=get_settings().aws_region)


def _format_passages(chunks: list[Chunk]) -> str:
    return "\n\n".join(f"[{i}] {c.text}" for i, c in enumerate(chunks, 1))


def _conversation_block() -> str:
    history = conversation.render()
    return f"<conversation>\n{history}\n</conversation>\n\n" if history else ""


class SpokenSentences:
    """The spoken answer's sentences, taken as the model finishes each item of `spoken_sentences`.

    The sentences are separate items of the tool call (see prompts.SPOKEN_SENTENCES_FIELD), so
    nothing here has to find where a sentence ends. `take` is given the items finished so far and
    returns those not seen before that fit the word cap. It stops at the cap: an item that would take
    the total over `limit` is not returned, nor is anything after it.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.parts: list[str] = []
        self.capped = False
        self._words = 0
        self._seen = 0

    def take(self, items: list) -> list[str]:
        new: list[str] = []
        for item in items[self._seen :]:
            self._seen += 1
            sentence = " ".join(str(item).split())
            if self.capped or not sentence:
                continue
            words = word_count(sentence)
            if self._words + words > self.limit:
                self.capped = True
                continue
            self._words += words
            self.parts.append(sentence)
            new.append(sentence)
        return new

    def add(self, extra: str) -> bool:
        """Add one more part (the follow-up offer), if it fits."""
        extra = " ".join(extra.split())
        if not extra or self.capped or self._words + word_count(extra) > self.limit:
            return False
        self._words += word_count(extra)
        self.parts.append(extra)
        return True


def _follow_up_settled(fields: dict, partial: tuple[str, str] | None) -> bool:
    """Whether the follow-up offer, which comes right after the spoken answer, is known: written,
    or skipped because the model went on to the reading answer."""
    return "follow_up" in fields or "answer" in fields or bool(partial and partial[0] == "answer")


def _joined(items) -> str:
    if not isinstance(items, list):
        return ""
    return " ".join(" ".join(str(i).split()) for i in items if str(i).strip())


def _stream_tool_input(
    request: dict,
    listener: Listener,
    gate: str | None,
    sentences: bool = False,
    follow_up: bool = False,
) -> dict | None:
    """`converse_stream` for a forced tool call: tell `listener` about the spoken and answer
    fields as they arrive and return the finished tool input.

    With `gate`, nothing is reported until that boolean field is true, so an answer the
    model marks as not found is never spoken or shown.

    With `sentences`, the tool writes the spoken answer as `spoken_sentences`, a list of sentences,
    and each item is reported ("spoken_part") as soon as it is finished, within the word cap. The
    returned input's `spoken` is exactly those sentences joined. If not even the first fits the cap,
    nothing is reported and `spoken` is all of them, for the pipeline to shorten.

    With `follow_up`, the spoken answer is reported once the follow-up offer after it is known, with
    the offer added if it passes the checks and fits the cap (`with_follow_up`); with `sentences` it
    is one more part. The returned input then has the offer already in `spoken` and an empty
    `follow_up`, so it is never added twice.
    """
    stream = _client().converse_stream(**request)["stream"]
    limit = get_settings().voice_max_words
    raw = ""
    spoken_sent = False
    spoken_said: str | None = None  # the single "spoken" report, as sent
    follow_up_used = False
    answer_sent = 0
    taken = SpokenSentences(limit) if sentences else None
    stop_reason = None
    try:
        for event in stream:
            # Stop reading (and, via `finally`, close the stream so Bedrock stops generating) as
            # soon as nobody is waiting for this answer.
            turn.checkpoint()
            if "messageStop" in event:
                stop_reason = event["messageStop"].get("stopReason")
            piece = event.get("contentBlockDelta", {}).get("delta", {}).get("toolUse")
            if not piece:
                continue
            raw += piece.get("input", "")
            fields, partial = scan_object(raw)
            if gate and fields.get(gate) is not True:
                continue
            settled = not follow_up or _follow_up_settled(fields, partial)

            if taken:
                items, closed = scan_string_arrays(raw).get("spoken_sentences", ([], False))
                for sentence in taken.take(items):
                    listener("spoken_part", sentence)
                if follow_up and closed and taken.parts and settled and not follow_up_used:
                    follow_up_used = True
                    so_far = " ".join(taken.parts)
                    extra = with_follow_up(so_far, str(fields.get("follow_up") or ""), limit)[len(so_far) :]
                    if taken.add(extra):
                        listener("spoken_part", taken.parts[-1])
            else:
                spoken = fields.get("spoken")
                if not spoken_sent and isinstance(spoken, str) and spoken.strip() and settled:
                    spoken_sent = True
                    # Too long: left for the pipeline, which shortens it before speech.
                    if word_count(spoken.strip()) <= limit:
                        said = spoken.strip()
                        if follow_up:
                            follow_up_used = True
                            said = with_follow_up(said, str(fields.get("follow_up") or ""), limit)
                        spoken_said = said
                        listener("spoken", said)

            text = fields.get("answer")
            if text is None and partial and partial[0] == "answer":
                text = partial[1]
            if isinstance(text, str) and len(text) > answer_sent:
                listener("answer", text[answer_sent:])
                answer_sent = len(text)
    finally:
        stream.close()
    try:
        data = json.loads(raw)
    except ValueError:
        if stop_reason != "max_tokens":
            return None
        # The model ran out of tokens mid-answer, so the JSON is cut off. Most of the answer has
        # already been shown and spoken: keep the fields that arrived, plus the text so far of
        # the field being written, rather than reporting the whole turn as not found.
        data, partial = scan_object(raw)
        if partial:
            data[partial[0]] = partial[1]
        if sentences:
            data["spoken_sentences"] = scan_string_arrays(raw).get("spoken_sentences", ([], False))[0]
        if gate and data.get(gate) is not True:
            return None
        log.warning("Model hit the token limit; using the %d characters received", len(raw))
    if not isinstance(data, dict):
        return None
    if taken is not None:
        # What was spoken is final: the answer's spoken text must match it exactly.
        data["spoken"] = " ".join(taken.parts) if taken.parts else _joined(data.get("spoken_sentences"))
        if taken.parts and follow_up_used:
            data["follow_up"] = ""  # already one of the parts, if it was usable
    elif follow_up_used and spoken_said is not None:
        data["spoken"] = spoken_said
        data["follow_up"] = ""
    return data


def _tool_input(
    system: str, tool: dict, user_text: str, gate: str | None = None
) -> dict | None:
    """Make the model call `tool` and return its input, or None if it did not. A tool with a
    `follow_up` field gets the offer handled while streaming (see `_stream_tool_input`)."""
    name = tool["toolSpec"]["name"]
    request = dict(
        modelId=get_settings().bedrock_model_id,
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": user_text}]}],
        toolConfig={"tools": [tool], "toolChoice": {"tool": {"name": name}}},
        # No temperature: Claude 5 models reject it. The forced tool call keeps the output structured.
        inferenceConfig={"maxTokens": 2048},
    )
    properties = tool["toolSpec"]["inputSchema"]["json"]["properties"]
    sentences = "spoken_sentences" in properties
    listener = _listener.get()
    if listener is not None:
        return _stream_tool_input(request, listener, gate, sentences, "follow_up" in properties)
    resp = _client().converse(**request)
    for block in resp["output"]["message"]["content"]:
        tool_use = block.get("toolUse")
        if tool_use and tool_use["name"] == name:
            data = tool_use["input"]
            if sentences and isinstance(data, dict):
                data["spoken"] = _joined(data.get("spoken_sentences"))
            return data
    return None


def _speak_by_sentence() -> bool:
    """Whether this answer is streamed to a listener that wants it a sentence at a time."""
    return _listener.get() is not None and _sentences.get()


def _follow_up_words() -> int:
    s = get_settings()
    return s.spoken_follow_up_max_words if s.spoken_follow_up_enabled else 0


def _continuing_block(already_said: str | None, original_question: str | None) -> str:
    """What the person already heard of the answer they want more of, and what they first asked."""
    if not already_said:
        return ""
    text = f"<already_said>\n{already_said}\n</already_said>\n\n"
    if original_question:
        text += f"Original question: {original_question}\n"
    return text


def answer(
    question: str,
    chunks: list[Chunk],
    already_said: str | None = None,
    original_question: str | None = None,
) -> LlmAnswer:
    """Ask the model for a detailed answer and a short spoken answer, using only the chunks.

    With `already_said` the person asked to hear more of an earlier answer to `original_question`
    from these same passages: the model says what comes next, or found=false if nothing does."""
    user_text = (
        f"{_conversation_block()}<passages>\n{_format_passages(chunks)}\n</passages>\n\n"
        f"{_continuing_block(already_said, original_question)}Question: {question}"
    )
    words = _follow_up_words()
    by_sentence = _speak_by_sentence()
    system = answer_system_prompt(
        get_settings().spoken_target_words, words, bool(already_said), by_sentence
    )
    tool = answer_tool(words > 0, by_sentence, get_settings().spoken_target_words)
    data = _tool_input(system, tool, user_text, gate="found")
    if data is None:
        # The model did not call the tool: treat as not answerable rather than guess.
        return LlmAnswer(found=False, answer="", spoken="")
    return LlmAnswer(
        found=bool(data.get("found")),
        answer=str(data.get("answer", "")).strip(),
        spoken=str(data.get("spoken", "")).strip(),
        follow_up=str(data.get("follow_up") or "").strip(),
    )


@dataclass
class IncidentAnswer:
    answer: str
    spoken: str
    teams_involved: list[str]
    blocking_teams: list[str]
    follow_up: str = ""  # as in LlmAnswer


def _names(value) -> list[str]:
    return [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else []


def incident_answer(
    question: str,
    incident_text: str,
    already_said: str | None = None,
    original_question: str | None = None,
) -> IncidentAnswer | None:
    """Ask the model to report on one incident, using only its record. With `already_said`, as in
    `answer`: None when the record adds nothing to what was said."""
    user_text = (
        f"{_conversation_block()}<incident>\n{incident_text}\n</incident>\n\n"
        f"{_continuing_block(already_said, original_question)}Question: {question}"
    )
    words = _follow_up_words()
    continuing = bool(already_said)
    by_sentence = _speak_by_sentence()
    system = incident_system_prompt(get_settings().spoken_target_words, words, continuing, by_sentence)
    data = _tool_input(
        system,
        incident_tool(words > 0, continuing, by_sentence, get_settings().spoken_target_words),
        user_text,
        gate="found" if continuing else None,
    )
    if data is None or (continuing and data.get("found") is not True):
        return None
    answer = str(data.get("answer", "")).strip()
    if not answer:
        return None
    return IncidentAnswer(
        answer=answer,
        spoken=str(data.get("spoken", "")).strip(),
        teams_involved=_names(data.get("teams_involved")),
        blocking_teams=_names(data.get("blocking_teams")),
        follow_up=str(data.get("follow_up") or "").strip(),
    )


def shorten(spoken: str, limit: int) -> str:
    """Ask the model to rewrite a spoken answer in at most `limit` words."""
    resp = _client().converse(
        modelId=get_settings().bedrock_model_id,
        messages=[
            {
                "role": "user",
                "content": [{"text": SHORTEN_PROMPT.format(limit=limit, spoken=spoken)}],
            }
        ],
        # No temperature: Claude 5 models reject it.
        inferenceConfig={"maxTokens": 300},
    )
    parts = resp["output"]["message"]["content"]
    return " ".join(p["text"] for p in parts if "text" in p).strip()

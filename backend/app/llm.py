import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

import boto3

from . import conversation, turn
from .config import get_settings
from .json_stream import scan_object
from .kb import Chunk
from .prompts import (
    INCIDENT_SYSTEM_PROMPT,
    SHORTEN_PROMPT,
    SUBMIT_ANSWER_TOOL,
    SUBMIT_INCIDENT_TOOL,
    SYSTEM_PROMPT,
)
from .voice_limit import word_count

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


@lru_cache
def _client():
    return boto3.client("bedrock-runtime", region_name=get_settings().aws_region)


def _format_passages(chunks: list[Chunk]) -> str:
    return "\n\n".join(f"[{i}] {c.text}" for i, c in enumerate(chunks, 1))


def _conversation_block() -> str:
    history = conversation.render()
    return f"<conversation>\n{history}\n</conversation>\n\n" if history else ""


_SENTENCE_END = re.compile(r"[.!?]+[\"')\]]*(?=\s)")


class SentenceSplitter:
    """Cuts the spoken answer into sentences while the model is still writing it.

    `feed` is given everything of the spoken field written so far and returns the sentences that
    have been completed since the last call. A sentence is complete once it ends in . ! or ? and
    whitespace follows, or once the field itself is complete (so its last words are never lost,
    even without final punctuation). It stops at the word cap: a sentence that would take the
    total over `limit` is not returned, nor is anything after it.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.parts: list[str] = []
        self.capped = False
        self._words = 0
        self._consumed = 0

    def _take(self, sentence: str) -> str | None:
        sentence = " ".join(sentence.split())
        if not sentence:
            return None
        words = word_count(sentence)
        if self.capped or self._words + words > self.limit:
            self.capped = True
            return None
        self._words += words
        self.parts.append(sentence)
        return sentence

    def feed(self, text: str, complete: bool) -> list[str]:
        found: list[str] = []
        while not self.capped:
            rest = text[self._consumed :]
            stripped = rest.lstrip()
            self._consumed += len(rest) - len(stripped)
            match = _SENTENCE_END.search(stripped)
            if match:
                self._consumed += match.end()
                sentence = self._take(stripped[: match.end()])
            elif complete and stripped:
                self._consumed += len(stripped)
                sentence = self._take(stripped)
            else:
                break
            if sentence:
                found.append(sentence)
        return found


def _stream_tool_input(
    request: dict, listener: Listener, gate: str | None, sentences: bool = False
) -> dict | None:
    """`converse_stream` for a forced tool call: tell `listener` about the spoken and answer
    fields as they arrive and return the finished tool input.

    With `gate`, nothing is reported until that boolean field is true, so an answer the
    model marks as not found is never spoken or shown.

    With `sentences`, the spoken field is reported sentence by sentence ("spoken_part") as it is
    written, and the returned input's `spoken` is exactly those sentences joined. If no whole
    sentence fits the word cap, the single "spoken" report is used as usual.
    """
    stream = _client().converse_stream(**request)["stream"]
    limit = get_settings().voice_max_words
    raw = ""
    spoken_sent = False
    answer_sent = 0
    splitter = SentenceSplitter(limit) if sentences else None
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

            spoken = fields.get("spoken")
            if splitter:
                written = spoken if isinstance(spoken, str) else None
                if written is None and partial and partial[0] == "spoken":
                    written = partial[1]
                for sentence in splitter.feed(written or "", complete=isinstance(spoken, str)):
                    listener("spoken_part", sentence)
            if splitter and splitter.parts:
                pass  # already being spoken sentence by sentence
            elif not spoken_sent and isinstance(spoken, str) and spoken.strip():
                spoken_sent = True
                # Too long: left for the pipeline, which shortens it before speech.
                if word_count(spoken.strip()) <= limit:
                    listener("spoken", spoken.strip())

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
        if gate and data.get(gate) is not True:
            return None
        log.warning("Model hit the token limit; using the %d characters received", len(raw))
    if not isinstance(data, dict):
        return None
    if splitter and splitter.parts:
        # What was spoken is final: the answer's spoken text must match it exactly.
        data["spoken"] = " ".join(splitter.parts)
    return data


def _tool_input(
    system: str, tool: dict, user_text: str, gate: str | None = None
) -> dict | None:
    """Make the model call `tool` and return its input, or None if it did not."""
    name = tool["toolSpec"]["name"]
    request = dict(
        modelId=get_settings().bedrock_model_id,
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": user_text}]}],
        toolConfig={"tools": [tool], "toolChoice": {"tool": {"name": name}}},
        # No temperature: Claude 5 models reject it. The forced tool call keeps the output structured.
        inferenceConfig={"maxTokens": 2048},
    )
    listener = _listener.get()
    if listener is not None:
        return _stream_tool_input(request, listener, gate, _sentences.get())
    resp = _client().converse(**request)
    for block in resp["output"]["message"]["content"]:
        tool_use = block.get("toolUse")
        if tool_use and tool_use["name"] == name:
            return tool_use["input"]
    return None


def answer(question: str, chunks: list[Chunk]) -> LlmAnswer:
    """Ask the model for a detailed answer and a short spoken answer, using only the chunks."""
    user_text = (
        f"{_conversation_block()}<passages>\n{_format_passages(chunks)}\n</passages>\n\n"
        f"Question: {question}"
    )
    data = _tool_input(SYSTEM_PROMPT, SUBMIT_ANSWER_TOOL, user_text, gate="found")
    if data is None:
        # The model did not call the tool: treat as not answerable rather than guess.
        return LlmAnswer(found=False, answer="", spoken="")
    return LlmAnswer(
        found=bool(data.get("found")),
        answer=str(data.get("answer", "")).strip(),
        spoken=str(data.get("spoken", "")).strip(),
    )


@dataclass
class IncidentAnswer:
    answer: str
    spoken: str
    teams_involved: list[str]
    blocking_teams: list[str]


def _names(value) -> list[str]:
    return [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else []


def incident_answer(question: str, incident_text: str) -> IncidentAnswer | None:
    """Ask the model to report on one incident, using only its record."""
    user_text = (
        f"{_conversation_block()}<incident>\n{incident_text}\n</incident>\n\nQuestion: {question}"
    )
    data = _tool_input(INCIDENT_SYSTEM_PROMPT, SUBMIT_INCIDENT_TOOL, user_text)
    if data is None:
        return None
    answer = str(data.get("answer", "")).strip()
    if not answer:
        return None
    return IncidentAnswer(
        answer=answer,
        spoken=str(data.get("spoken", "")).strip(),
        teams_involved=_names(data.get("teams_involved")),
        blocking_teams=_names(data.get("blocking_teams")),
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

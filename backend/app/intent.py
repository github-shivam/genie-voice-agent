"""Decide whether a question is about a live incident or about the knowledge base.

A small model reads the question (with the conversation so far and the incident discussed
in the previous answer, so "is it resolved?" or "tell me more" can be resolved) and returns a
structured routing decision.
"""

from dataclasses import dataclass
from typing import Literal

from . import conversation
from .config import get_settings
from .incidents import STATE_FILTERS
from .llm import _client
from .prompts import INTENT_SYSTEM_PROMPT, SUBMIT_INTENT_TOOL

MAX_NAME_CHARS = 80
MAX_QUESTION_CHARS = 300


KINDS = ("incident", "incident_list", "p1_list", "knowledge")
_PRIORITY_WORDS = {"critical": "1", "high": "2", "moderate": "3", "medium": "3", "low": "4", "planning": "5"}


@dataclass
class Intent:
    kind: Literal["incident", "incident_list", "p1_list", "knowledge"]
    incident_number: str | None = None
    incident_name: str = ""
    about_previous: bool = False
    # The question rewritten so it makes sense without the chat, used to search the KB.
    standalone_question: str = ""
    # Filters for an "incident_list" question. Empty means any.
    list_state: str = ""  # a key of incidents.STATE_FILTERS
    list_priority: str = ""  # "1".."5"
    list_group: str = ""


def _digits(value) -> str:
    return "".join(c for c in str(value or "") if c.isascii() and c.isdigit())


def _clean_number(value) -> str | None:
    """INC plus seven digits from whatever the model wrote, or None if it is not a number."""
    digits = _digits(value)
    return "INC" + digits.zfill(7) if 5 <= len(digits) <= 7 else None


def _clean_state(value) -> str:
    """A STATE_FILTERS key from "On Hold", "in-progress", "active" and the like, else ""."""
    words = str(value or "").lower().replace("-", " ").replace("_", " ").split()
    state = "_".join(words)
    state = {"active": "open", "cancelled": "canceled", "onhold": "on_hold"}.get(state, state)
    return state if state in STATE_FILTERS else ""


def _clean_priority(value) -> str:
    """"1".."5" from "P2", "2", "priority 2" or "high", else ""."""
    text = str(value or "").strip().lower()
    if text in _PRIORITY_WORDS:
        return _PRIORITY_WORDS[text]
    digits = _digits(text)
    return digits if digits in ("1", "2", "3", "4", "5") else ""


def classify(question: str, previous_incident: str | None = None) -> Intent | None:
    """The routing decision for a question, or None if the model gave no usable answer.

    Raises the usual boto errors if the model call fails; the caller decides how to fall back.
    """
    model_id = get_settings().intent_model_id
    if not model_id:
        return None
    user_text = f"Previous incident discussed: {previous_incident or 'none'}\n\n"
    if history := conversation.render():
        user_text += f"Conversation so far:\n{history}\n\n"
    user_text += f"Question: {question}"
    resp = _client().converse(
        modelId=model_id,
        system=[{"text": INTENT_SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": [{"text": user_text}]}],
        toolConfig={
            "tools": [SUBMIT_INTENT_TOOL],
            "toolChoice": {"tool": {"name": "route_question"}},
        },
        # No temperature: Claude 5 models reject the parameter. The forced tool call keeps
        # the output structured.
        inferenceConfig={"maxTokens": 200},
    )
    for block in resp["output"]["message"]["content"]:
        tool = block.get("toolUse")
        if tool and tool["name"] == "route_question":
            data = tool["input"]
            kind = data.get("kind")
            if kind not in KINDS:
                return None
            return Intent(
                kind=kind,
                incident_number=_clean_number(data.get("incident_number")),
                incident_name=str(data.get("incident_name") or "").strip()[:MAX_NAME_CHARS],
                about_previous=bool(data.get("about_previous")) and bool(previous_incident),
                standalone_question=str(data.get("standalone_question") or "").strip()[
                    :MAX_QUESTION_CHARS
                ],
                list_state=_clean_state(data.get("state")),
                list_priority=_clean_priority(data.get("priority")),
                list_group=str(data.get("group") or "").strip()[:MAX_NAME_CHARS],
            )
    return None

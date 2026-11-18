"""The agent: a model that answers each question by choosing tools.

Each step, the agent model (AGENT_MODEL_ID, a small fast model) sees the question, the conversation,
the incident the previous answer was about, any change waiting for confirmation, and what its earlier
tool calls returned. It must call one of the tools offered. A tool either finishes the turn with the
answer the person gets (`Final`) or tells the agent what it found (`Observation`), and the agent
decides the next step: another tool, another try with different words, or a reply.

What the agent may decide, and what it may not:
- It decides which source a question needs, which incident is meant (numbers typed or spoken,
  names, "the second one", "is it resolved?"), whether to try again, when to ask back, whether a
  reply confirms a waiting change, and how to word its replies and read-backs.
- It cannot answer facts itself. Answers come from the tools, which keep the grounding rules in
  pipeline.py (no passages, no answer model call; the `found` gate; incident answers only from the
  record). Its own replies (`respond`) are never marked as grounded.
- It cannot give itself rights. The tools that change incidents are only offered when
  actions.allowed() says so, and nothing is written until the person confirms the exact change.
- It has limits: AGENT_MAX_STEPS model calls and AGENT_TIME_BUDGET_SECS. The last allowed call
  can only reply.

Tools are entries in TOOLS; adding one does not change the loop. If the agent model is off or a
call to it fails, the question is answered from the knowledge base as asked, as before.
"""

import json
import logging
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Callable

from botocore.exceptions import BotoCoreError, ClientError

from . import actions, answers, conversation, llm, personalize, pipeline, topic_catalog, turn
from .config import get_settings
from .incident_admin import IncidentNotFound
from .incident_sources import IncidentSourceError
from .incidents import (
    HOLD_REASONS,
    PRIORITY_LABELS,
    STATE_FILTERS,
    STATE_LABELS,
    filter_incidents,
    find_by_name,
    label,
    raw_value,
)
from .kb import Chunk
from .prompts import APOLOGY_PREFIX, NOT_COVERED_SPOKEN, SUGGESTION_LEAD_INS, agent_system_prompt
from .schemas import ChatResponse, IncidentChoice, TopicSuggestion
from .spoken_line import check_spoken_line
from .topic_catalog import Topic
from .tts_text import strip_markdown
from .voice_limit import enforce_word_cap, word_count

log = logging.getLogger("voice_ai_genie")

MAX_TOKENS = 1500  # a read-back can carry a note of up to 2000 characters
MAX_QUERY_CHARS = 300
MAX_NAME_CHARS = 80
MAX_ANSWER_CHARS = 4000
# How many matching incidents the agent is shown when it has to pick or ask.
MAX_OBSERVED = 10

_clock = time.monotonic  # replaced in tests


def _client():
    return llm._client()


@dataclass
class Final:
    """The tool has the answer: the turn ends with this response."""

    response: ChatResponse


@dataclass
class Observation:
    """What the tool found, for the agent to read before its next step."""

    text: str


Outcome = Final | Observation


@dataclass
class AgentTurn:
    question: str
    incident_context: str | None
    speculative: Future | None = None
    searched: dict[str, list[Chunk]] = field(default_factory=dict)
    # Incidents the tools returned this turn, by number: the agent may offer them as choices or
    # say a reply is about one of them.
    seen: dict[str, dict] = field(default_factory=dict)
    # Verified topics the catalog offered this turn, by id: the only ones respond may suggest.
    topics: dict[str, Topic] = field(default_factory=dict)
    used_incidents: bool = False
    done: tuple | None = None  # (StoredAction, record) once a change was written this turn

    def search(self, query: str) -> list[Chunk]:
        """Passages for `query`. The early search for the question as asked is used once, when
        the query is the same text; a query already searched this turn is not searched again."""
        key = " ".join(query.lower().split())
        if key not in self.searched:
            early, self.speculative = self.speculative, None
            self.searched[key] = pipeline.search_kb(query, self.question, early)
        return self.searched[key]

    def remember(self, rows: list[dict]) -> None:
        self.used_incidents = True
        for r in rows:
            if number := raw_value(r.get("number")):
                self.seen[number] = r


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    run: Callable[[AgentTurn, dict], Outcome]
    available: Callable[[], bool] = lambda: True
    # Runs before the other tools called in the same step (confirming or cancelling a change
    # must happen even if another call in that step finishes the turn).
    first: bool = False
    # What this tool lets Genie do for the person, in their terms, for "what can you do?" and for
    # suggesting what Genie can help with (capabilities.py). Empty for tools that are only part of
    # how Genie works (replying, confirming). Keep it to a few words: the fixed "what can you do?"
    # reply joins all of them into one spoken line, and a test holds it to the reply word limit.
    capability: str = ""

    def spec(self) -> dict:
        return {
            "toolSpec": {
                "name": self.name,
                "description": self.description,
                "inputSchema": {"json": self.schema},
            }
        }


# --- reading tool input ---------------------------------------------------------------------


def _text(data: dict, key: str, limit: int) -> str:
    return " ".join(str(data.get(key) or "").split())[:limit]


def _digits(value) -> str:
    return "".join(c for c in str(value or "") if c.isascii() and c.isdigit())


def clean_number(value) -> str | None:
    """INC plus seven digits from whatever the model wrote, or None if it is not a number."""
    digits = _digits(value)
    return "INC" + digits.zfill(7) if 5 <= len(digits) <= 7 else None


def clean_state(value) -> str:
    """A STATE_FILTERS key from "On Hold", "in-progress" and the like, else ""."""
    state = "_".join(str(value or "").lower().replace("-", " ").replace("_", " ").split())
    return state if state in STATE_FILTERS else ""


def clean_priority(value) -> str:
    """"1".."5" from "P2", "2" or "priority 2", else ""."""
    digits = _digits(value)
    return digits if digits in PRIORITY_LABELS else ""


def _codes(labels: dict[str, str]) -> str:
    return ", ".join(f"{code} = {name}" for code, name in labels.items())


def _summary(r: dict) -> str:
    """One line about an incident for the agent: enough to tell incidents apart and to propose a
    change from its current values."""
    state = raw_value(r.get("state"))
    parts = [
        STATE_LABELS.get(state) or label(r.get("state")) or "state unknown",
        PRIORITY_LABELS.get(raw_value(r.get("priority"))) or "",
        f"group {label(r.get('assignment_group'))}" if label(r.get("assignment_group")) else "",
        f"assigned to {label(r.get('assigned_to'))}" if label(r.get("assigned_to")) else "",
        f"on hold: {HOLD_REASONS.get(raw_value(r.get('hold_reason')), '')}" if state == "3" else "",
    ]
    details = ", ".join(p for p in parts if p)
    return f"- {raw_value(r.get('number'))}: {raw_value(r.get('short_description'))} ({details})"


# --- read tools -----------------------------------------------------------------------------


def _key(text: str) -> str:
    return " ".join(text.lower().split())


def _offer_topics(t: AgentTurn, query: str) -> str:
    """The verified topics nearest a search that did not answer, recorded on the turn so respond
    may suggest them, as text for the agent. Empty with the catalog off or nothing near enough."""
    topics = [
        topic
        for topic in topic_catalog.suggest(query)
        if _key(topic.question) not in t.searched  # asked this turn and not answered: never offered
    ]
    if not topics:
        return ""
    for topic in topics:
        t.topics[topic.id] = topic
    # Ids only: Genie names the topics after the reply, so the agent is not given their names and
    # cannot word them into its own text.
    return (
        f"\nVerified answerable topics near this, ranked, which you may offer by passing their ids "
        f'in respond "suggestions": {", ".join(topic.id for topic in topics)}. Genie names them to '
        "the user after your reply; do not describe or refer to them."
    )


def _search_knowledge_base(t: AgentTurn, data: dict) -> Outcome:
    query = _text(data, "query", MAX_QUERY_CHARS) or t.question
    key = _key(query)
    if key in t.searched:
        return Observation(
            f'"{query}" was already searched in this turn; it did not answer the question.'
            + _offer_topics(t, query)
        )
    chunks = t.search(query)
    answer = pipeline.answer_from_passages(t.question, chunks)
    if answer is not None:
        return Final(answer)
    if not chunks:
        return Observation(f'The knowledge base has nothing relevant to "{query}".' + _offer_topics(t, query))
    return Observation(
        f'Passages were found for "{query}", but they do not answer the question.' + _offer_topics(t, query)
    )


def _get_incident(t: AgentTurn, data: dict) -> Outcome:
    number = clean_number(data.get("number"))
    if not number:
        return Observation("That is not an incident number. Numbers look like INC0010002.")
    t.used_incidents = True
    turn.checkpoint()
    llm.notify("progress", "reading_incident")
    record = pipeline.get_source().get_incident(number)
    if not record:
        return Observation(f"There is no incident {number}.")
    t.remember([record])
    return Final(pipeline.report_on_incident(t.question, record))


def _find_incidents(t: AgentTurn, data: dict) -> Outcome:
    name = _text(data, "name", MAX_NAME_CHARS)
    state, priority = clean_state(data.get("state")), clean_priority(data.get("priority"))
    group = _text(data, "group", MAX_NAME_CHARS)
    purpose = str(data.get("purpose") or "show")
    t.used_incidents = True
    if purpose == "show":
        return Final(pipeline.run_incident_list_chat(t.question, state, priority, group, name))

    rows = filter_incidents(pipeline.get_source().get_recent_incidents(), state, priority, group)
    matches = find_by_name(name, rows, incident_word=True) if name else rows
    if purpose == "identify" and len(matches) == 1:
        t.remember(matches)
        return Final(pipeline.run_incident_chat(t.question, raw_value(matches[0].get("number"))))
    if not matches:
        what = pipeline._describe_filter(state, priority, group, name, plural=True)
        return Observation(f"No {what}{pipeline._filter_window(state)}.")
    shown = matches[:MAX_OBSERVED]
    t.remember(shown)
    more = f"\n(and {len(matches) - len(shown)} more)" if len(matches) > len(shown) else ""
    heading = "Matching incidents" if len(matches) == 1 else f"{len(matches)} incidents match"
    return Observation(f"{heading}:\n" + "\n".join(_summary(r) for r in shown) + more)


def _list_active_p1s(t: AgentTurn, data: dict) -> Outcome:
    t.used_incidents = True
    return Final(pipeline.run_active_p1_chat(t.question))


def _continue_previous_answer(t: AgentTurn, data: dict) -> Outcome:
    stored = answers.recall()
    if stored is None:
        return Observation(
            "There is no earlier answer to go on with (none lately, or it has expired). "
            "Answer the question another way."
        )
    if stored.kind == "incident":
        t.used_incidents = True
    response = pipeline.continue_answer(t.question, stored)
    if response is None:
        return Observation(
            "The earlier answer's sources hold nothing more on that question than was already said."
        )
    return Final(response)


def _can_continue() -> bool:
    return answers.enabled()


REASONS = ("clarify", "not_found", "cannot_do", "done", "other")


def _respond(t: AgentTurn, data: dict) -> Outcome:
    answer = str(data.get("answer") or "").strip()[:MAX_ANSWER_CHARS]
    if not answer:
        return Observation("respond needs an answer.")
    spoken = " ".join(str(data.get("spoken") or "").split()) or strip_markdown(answer)
    spoken = enforce_word_cap(spoken, get_settings().voice_max_words, llm.shorten)
    reason = str(data.get("reason") or "other")
    # Only a not-found reply carries suggestions: their spoken form may replace the agent's line
    # with NOT_COVERED_SPOKEN, which would contradict any other kind of reply (a question back).
    suggested = _suggested(t, data) if reason == "not_found" else []
    answer, spoken, topics = _with_suggestions(t, answer, spoken, suggested)
    # The name is added here, never by the model (personalize.py decides when it is due).
    if reason in ("not_found", "cannot_do"):
        answer, spoken = personalize.apologize(answer, spoken)
    elif reason == "clarify":
        spoken = personalize.addressed(spoken, "clarify")

    offered = data.get("choices") if isinstance(data.get("choices"), list) else []
    # Only incidents a tool returned this turn can be offered, so a choice is always real.
    numbers = [n for n in (clean_number(v) for v in offered) if n in t.seen]
    choices = [
        IncidentChoice(
            number=n,
            title=raw_value(t.seen[n].get("short_description")),
            group=label(t.seen[n].get("assignment_group")),
        )
        for n in dict.fromkeys(numbers)
    ]
    record = None
    if t.done:
        record = t.done[1]
    elif (n := clean_number(data.get("incident_number"))) and n in t.seen:
        record = t.seen[n]
    return Final(
        ChatResponse(
            answer=answer,
            spoken=spoken,
            grounded=False,
            sources=[],
            kind="incident" if (t.used_incidents or record or choices) else "kb",
            incident=actions.card(record) if record else None,
            choices=choices,
            suggestions=[TopicSuggestion(id=x.id, label=x.label, question=x.question) for x in topics],
        )
    )


def _suggested(t: AgentTurn, data: dict) -> list[Topic]:
    """The topics respond asked to suggest that may be: only ids the catalog offered this turn,
    each once, none whose question was searched this turn without an answer, at most
    TOPIC_SUGGESTIONS_K, and only labels that pass the spoken-line checks."""
    s = get_settings()
    asked = data.get("suggestions") if isinstance(data.get("suggestions"), list) else []
    ids = [i for i in dict.fromkeys(str(v).strip() for v in asked) if i in t.topics]
    topics = [t.topics[i] for i in ids if _key(t.topics[i].question) not in t.searched]
    return [x for x in topics if check_spoken_line(x.label, s.topic_label_max_words)][: s.topic_suggestions_k]


def _pick_lead_in(question: str) -> str:
    """One of SUGGESTION_LEAD_INS, by hashing the question, as the canned acknowledgements are."""
    from .talker import _pick  # talker is built on capabilities, which is built on this module

    return _pick(SUGGESTION_LEAD_INS, question)


def _with_suggestions(
    t: AgentTurn, answer: str, spoken: str, topics: list[Topic]
) -> tuple[str, str, list[Topic]]:
    """The reply with the suggestions added by code: a fixed lead-in (picked by hashing the
    question) and the topics' labels, after the written and the spoken reply. The spoken reply is
    then the agent's short line, if it passes the spoken-line checks, or a fixed one; suggestions
    that would take it over VOICE_MAX_WORDS (with the name added) are left out."""
    if not topics:
        return answer, spoken, []
    from . import capabilities  # built on this module's TOOLS

    name = personalize.current().name
    # Room for "Sorry, <name>." or ", <name>", which may be added afterwards.
    limit = get_settings().voice_max_words - (word_count(APOLOGY_PREFIX.format(name=name)) if name else 0)
    line = check_spoken_line(spoken) or NOT_COVERED_SPOKEN
    while topics:
        offer = _pick_lead_in(t.question).format(
            topics=capabilities.join_items([x.label for x in topics])
        )
        if word_count(f"{line} {offer}") <= limit:
            return f"{answer}\n\n{offer}", f"{line} {offer}", topics
        topics = topics[:-1]
    return answer, spoken, []


# --- tools that change incidents (offered only when actions.allowed()) ------------------------


def _propose_change(t: AgentTurn, data: dict) -> Outcome:
    number = clean_number(data.get("number"))
    if not number:
        return Observation("That is not an incident number. Find the incident first.")
    read_back = str(data.get("read_back") or "").strip()[:MAX_ANSWER_CHARS]
    if not read_back:
        return Observation("propose_incident_change needs read_back.")
    t.used_incidents = True
    record = pipeline.get_source().get_incident(number)
    if not record:
        return Observation(f"There is no incident {number}.")
    t.remember([record])
    changes = data.get("changes") if isinstance(data.get("changes"), dict) else {}
    note = data.get("note") if isinstance(data.get("note"), dict) else None
    try:
        action = actions.propose(record, changes, note)
    except actions.ProposalError as e:
        return Observation(f"Nothing was saved: {e}. Fix the change, or ask the user.")
    except (BotoCoreError, ClientError) as e:
        log.error("Could not save a proposed change: %s", e)
        return Observation("The change could not be saved for confirmation. Tell the user to try again.")
    spoken = " ".join(str(data.get("spoken") or "").split()) or strip_markdown(read_back)
    spoken = enforce_word_cap(spoken, get_settings().voice_max_words, llm.shorten)
    return Final(
        ChatResponse(
            answer=read_back,
            spoken=spoken,
            grounded=False,
            sources=[],
            kind="incident",
            incident=actions.card(record),
            pending_action=action.view,
        )
    )


def _confirm_change(t: AgentTurn, data: dict) -> Outcome:
    try:
        action, record = actions.confirm()
    except actions.NoPendingAction:
        return Observation("No change is waiting any more (it expired or was already handled). Nothing was written.")
    except IncidentNotFound:
        return Observation("The incident no longer exists. Nothing more was written.")
    except (BotoCoreError, ClientError, IncidentSourceError) as e:
        log.error("Writing a confirmed change failed: %s", e)
        return Observation("Writing the change failed; it may be partly saved. Tell the user to check the incident.")
    t.done = (action, record)
    t.remember([record])
    return Observation(f"Written: {actions.describe(action)}. The incident is now:\n{_summary(record)}")


def _cancel_change(t: AgentTurn, data: dict) -> Outcome:
    try:
        dropped = actions.cancel()
    except (BotoCoreError, ClientError) as e:
        log.error("Cancelling a change failed: %s", e)
        return Observation("The waiting change could not be cancelled; it expires on its own shortly.")
    return Observation("The waiting change was cancelled. Nothing was written." if dropped else "No change was waiting.")


def _can_act() -> bool:
    return actions.allowed()


def _has_pending() -> bool:
    return actions.allowed() and actions.pending() is not None


_INCIDENT_FIELDS = {
    "state": {"type": "string", "enum": list(STATE_LABELS), "description": _codes(STATE_LABELS)},
    "hold_reason": {
        "type": "string",
        "enum": ["", *HOLD_REASONS],
        "description": f"Only with state 3 (On Hold). {_codes(HOLD_REASONS)}",
    },
    "priority": {"type": "string", "enum": list(PRIORITY_LABELS), "description": _codes(PRIORITY_LABELS)},
    "short_description": {"type": "string", "description": "The title."},
    "description": {"type": "string"},
    "assignment_group": {"type": "string", "description": "Team name, e.g. Network-Ops."},
    "assigned_to": {"type": "string", "description": "Person's name."},
    "close_notes": {"type": "string", "description": "Resolution notes."},
}

TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        Tool(
            "search_knowledge_base",
            "Search the voice AI knowledge base and answer from what it finds. Ends the turn with "
            "the answer when the passages hold it; otherwise says what was found.",
            {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "What to search for."}},
                "required": ["query"],
            },
            _search_knowledge_base,
            capability="answer voice AI questions",
        ),
        Tool(
            "get_incident",
            "Read one incident by number and answer the question from its record. Ends the turn "
            "unless there is no such incident.",
            {
                "type": "object",
                "properties": {"number": {"type": "string", "description": "e.g. INC0010002"}},
                "required": ["number"],
            },
            _get_incident,
            capability="give updates on incidents",
        ),
        Tool(
            "find_incidents",
            "Find open and recently changed incidents by name (what they affect) and filters. "
            'purpose "show": list them for the user (ends the turn). "identify": report on the one '
            'the user means (ends the turn when exactly one matches; otherwise returns the matches). '
            '"act": return the matches with their current values, to propose a change.',
            {
                "type": "object",
                "properties": {
                    "purpose": {"type": "string", "enum": ["show", "identify", "act"]},
                    "name": {"type": "string", "description": "Affected system, service or symptom."},
                    "state": {"type": "string", "enum": list(STATE_FILTERS)},
                    "priority": {"type": "string", "description": _codes(PRIORITY_LABELS)},
                    "group": {"type": "string", "description": "Assignment group or team."},
                },
                "required": ["purpose"],
            },
            _find_incidents,
            capability="find incidents by system, state, priority or team",
        ),
        Tool(
            "list_active_p1s",
            "List the active P1 incidents. Ends the turn: one is reported on, several are listed "
            "with a question asking which one.",
            {"type": "object", "properties": {}},
            _list_active_p1s,
            # Written as it is said: a model-written line with a digit is never spoken.
            capability="list the active priority one incidents",
        ),
        Tool(
            "continue_previous_answer",
            "Go on with the last answer from the knowledge base or an incident, from the same "
            "sources it came from, when the user's message adds no subject of its own and only asks "
            "for more of that answer, asks it to carry on from where it stopped, or accepts the "
            "offer it ended with: says what its sources hold beyond what was already said, including what was "
            "offered. Ends the turn, unless there is no such answer or nothing more to say.",
            {"type": "object", "properties": {}},
            _continue_previous_answer,
            available=_can_continue,
            capability="go deeper on my last answer",
        ),
        Tool(
            "respond",
            "Reply to the user yourself: ask which one, say something was not found or cannot be "
            "done, or report a change just written. Never states facts no tool returned, never names "
            "topics Genie could help with (pass suggestion ids instead) and never says how Genie "
            "works. Ends the turn.",
            {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "enum": list(REASONS)},
                    "answer": {"type": "string", "description": "For reading."},
                    "spoken": {"type": "string", "description": "Short plain version for speech."},
                    "choices": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Numbers of incidents offered to pick from.",
                    },
                    "suggestions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ids of topics a tool result in this turn listed as verified "
                        "answerable, to offer the user. Empty when none were listed.",
                    },
                    "incident_number": {
                        "type": "string",
                        "description": "The incident this reply is about, if any.",
                    },
                },
                "required": ["reason", "answer", "spoken"],
            },
            _respond,
        ),
        Tool(
            "propose_incident_change",
            "Propose a change to one incident: fields and/or a note. Nothing is written: the user "
            "sees the exact change and must confirm it. Ends the turn with your read-back.",
            {
                "type": "object",
                "properties": {
                    "number": {"type": "string"},
                    "changes": {
                        "type": "object",
                        "properties": _INCIDENT_FIELDS,
                        "description": "Only the fields the user asked to change.",
                    },
                    "note": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "visibility": {
                                "type": "string",
                                "enum": ["work_notes", "comments"],
                                "description": "work_notes are internal; comments are seen by the caller.",
                            },
                        },
                    },
                    "read_back": {
                        "type": "string",
                        "description": "What will change, exactly, and whether to go ahead. For reading.",
                    },
                    "spoken": {"type": "string", "description": "The read-back for speech."},
                },
                "required": ["number", "read_back", "spoken"],
            },
            _propose_change,
            available=_can_act,
            capability="change incidents once you confirm",
        ),
        Tool(
            "confirm_pending_action",
            "Write the change that is waiting, exactly as proposed, because the user agreed to it.",
            {"type": "object", "properties": {}},
            _confirm_change,
            available=_has_pending,
            first=True,
        ),
        Tool(
            "cancel_pending_action",
            "Drop the waiting change without writing anything.",
            {"type": "object", "properties": {}},
            _cancel_change,
            available=_has_pending,
            first=True,
        ),
    )
}


# --- the loop -------------------------------------------------------------------------------


def _user_text(t: AgentTurn, tools: list[Tool]) -> str:
    lines = [f"Incident discussed in the previous answer: {t.incident_context or 'none'}"]
    if any(tool.name == "propose_incident_change" for tool in tools):
        lines.append("Changing incidents: available for this user, after they confirm.")
    else:
        lines.append("Changing incidents: not available for this user.")
    if waiting := (actions.pending() if actions.allowed() else None):
        left = max(0, int(waiting.expires_at - actions._now()))
        lines.append(
            f"A change is waiting for the user's confirmation (expires in {left} seconds): "
            f"{actions.describe(waiting)}"
        )
    if get_settings().respond_capabilities_enabled:
        from . import capabilities  # built on this module's TOOLS

        lines.append(f"What Genie can do for this user:\n{capabilities.for_model()}")
    text = "\n".join(lines) + "\n\n"
    if history := conversation.render():
        text += f"Conversation so far:\n{history}\n\n"
    return text + f"Question: {t.question}"


def _fallback(t: AgentTurn) -> ChatResponse:
    """The answer when the agent cannot decide: what was written, if anything was; otherwise the
    knowledge base's answer to the question as asked."""
    if t.done:
        return actions.done_response(*t.done)
    key = " ".join(t.question.lower().split())
    if key in t.searched:
        return pipeline.answer_from_passages(t.question, t.searched[key]) or pipeline._not_found()
    early, t.speculative = t.speculative, None
    return pipeline.answer_from_kb(t.question, early)


def _call(tools: dict[str, Tool], t: AgentTurn, use: dict) -> Outcome:
    tool = tools.get(use.get("name"))
    if tool is None:
        return Observation(f"There is no tool called {use.get('name')!r}.")
    data = use.get("input") if isinstance(use.get("input"), dict) else {}
    return tool.run(t, data)


def _brief(data) -> str:
    text = json.dumps(data, ensure_ascii=False)
    return text if len(text) <= 200 else text[:197] + "..."


def run(question: str, incident_context: str | None = None) -> ChatResponse:
    """Answer `question`, letting the agent decide how."""
    t = AgentTurn(question, incident_context, pipeline._speculate(question))
    try:
        response = _loop(t)
        # A change still waiting at the end of the turn (the reply asked again, or answered
        # something else) is sent with every answer, so the screen always shows the one change
        # that can still be confirmed, with its buttons.
        if response.pending_action is None and actions.allowed() and (waiting := actions.pending()):
            response.pending_action = waiting.view
        return response
    finally:
        if t.speculative is not None:
            t.speculative.cancel()  # never needed: the answer came from somewhere else


def _loop(t: AgentTurn) -> ChatResponse:
    s = get_settings()
    if not s.agent_model_id:
        return _fallback(t)
    tools = [tool for tool in TOOLS.values() if tool.available()]
    by_name = {tool.name: tool for tool in tools}
    config_tools = [tool.spec() for tool in tools]
    messages = [{"role": "user", "content": [{"text": _user_text(t, tools)}]}]
    started = _clock()
    steps = max(1, s.agent_max_steps)

    for step in range(1, steps + 1):
        last = step == steps or _clock() - started >= s.agent_time_budget_secs
        turn.checkpoint()
        asked = _clock()
        try:
            resp = _client().converse(
                modelId=s.agent_model_id,
                system=[
                    {
                        "text": agent_system_prompt(
                            s.spoken_target_words, s.respond_capabilities_enabled, s.spoken_line_max_words
                        )
                    }
                ],
                messages=messages,
                toolConfig={
                    "tools": config_tools,
                    "toolChoice": {"tool": {"name": "respond"}} if last else {"any": {}},
                },
                # No temperature: Claude 5 models reject it.
                inferenceConfig={"maxTokens": MAX_TOKENS},
            )
        except (BotoCoreError, ClientError) as e:
            log.warning("Agent model failed at step %d, answering from the knowledge base: %s", step, e)
            return _fallback(t)
        turn.checkpoint()
        content = resp["output"]["message"]["content"]
        uses = [b["toolUse"] for b in content if "toolUse" in b]
        if not uses:
            log.warning("Agent called no tool at step %d, answering from the knowledge base", step)
            return _fallback(t)
        log.info("Agent step %d decided in %d ms", step, (_clock() - asked) * 1000)
        messages.append({"role": "assistant", "content": content})

        results = []
        for use in sorted(uses, key=lambda u: not getattr(by_name.get(u.get("name")), "first", False)):
            began = _clock()
            outcome = _call(by_name, t, use)
            log.info(
                "Agent step %d: %s %s -> %s in %d ms",
                step,
                use.get("name"),
                _brief(use.get("input")),
                "answer" if isinstance(outcome, Final) else _brief(outcome.text),
                (_clock() - began) * 1000,
            )
            if isinstance(outcome, Final):
                return outcome.response
            results.append(
                {"toolResult": {"toolUseId": use.get("toolUseId"), "content": [{"text": outcome.text}]}}
            )
        messages.append({"role": "user", "content": results})

    log.warning("Agent ran out of steps, answering from the knowledge base")
    return _fallback(t)

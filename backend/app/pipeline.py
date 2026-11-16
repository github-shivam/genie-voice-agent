import logging
import re
from concurrent.futures import Future, ThreadPoolExecutor

from botocore.exceptions import BotoCoreError, ClientError

from . import conversation, kb, llm, personalize, turn
from .config import get_settings
from .incident_sources import RECENT_DAYS, get_source
from .incidents import (
    STATE_FILTER_WORDS,
    STATE_LABELS,
    build_context,
    filter_incidents,
    find_by_name,
    label,
    raw_value,
    render,
)
from .intent import Intent
from .intent import classify as classify_intent
from .prompts import (
    INCIDENT_NAME_NOT_FOUND_TEXT,
    INCIDENT_NOT_FOUND_SPOKEN,
    INCIDENT_NOT_FOUND_TEXT,
    INCIDENT_UNAVAILABLE_TEXT,
    NO_ACTIVE_P1_TEXT,
    NO_LISTED_INCIDENTS_TEXT,
    NOT_FOUND_SPOKEN,
    NOT_FOUND_TEXT,
)
from .schemas import ChatResponse, IncidentCard, IncidentChoice, Source
from .tts_text import strip_markdown
from .voice_limit import enforce_word_cap

log = logging.getLogger("voice_ai_genie")

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}  # fmt: skip
_DIGIT_WORD_RE = re.compile(r"\b(" + "|".join(_DIGIT_WORDS) + r")\b")
# Speech-to-text may write the prefix as "INC", "I N C" or "I.N.C.".
_SPOKEN_INC_RE = re.compile(r"\bi[\s.]*n[\s.]*c\b")
_INCIDENT_NUMBER_RE = re.compile(
    r"(?:incident|inc)(?![a-z])[\s#:\-]*(?:number|no\.?)?[\s#:\-]*((?:\d[\s\-]*){5,7})(?!\d)"
)
MAX_LISTED = 4
# How many incidents a filtered list ("resolved tickets", "P2s") shows on screen.
MAX_FILTERED_LISTED = 10


def _normalize(text: str) -> str:
    text = _DIGIT_WORD_RE.sub(lambda m: _DIGIT_WORDS[m.group(1)], text.lower())
    return _SPOKEN_INC_RE.sub("inc", text)


def extract_incident_number(question: str) -> str | None:
    """An incident number like INC0010002, typed or spoken, or None."""
    m = _INCIDENT_NUMBER_RE.search(_normalize(question))
    if not m:
        return None
    return "INC" + re.sub(r"\D", "", m.group(1)).zfill(7)


def _not_found() -> ChatResponse:
    answer, spoken = personalize.apologize(NOT_FOUND_TEXT, NOT_FOUND_SPOKEN)
    return ChatResponse(answer=answer, spoken=spoken, grounded=False, sources=[])


def _incident_message(
    text: str, spoken: str | None = None, choices: list[IncidentChoice] | None = None
) -> ChatResponse:
    return ChatResponse(
        answer=text,
        spoken=spoken or text,
        grounded=False,
        sources=[],
        kind="incident",
        choices=choices or [],
    )


def _choices(incidents: list[dict]) -> list[IncidentChoice]:
    return [
        IncidentChoice(
            number=raw_value(i.get("number")),
            title=raw_value(i.get("short_description")),
            group=label(i.get("assignment_group")),
        )
        for i in incidents
    ]


def run_incident_chat(question: str, number: str) -> ChatResponse:
    turn.checkpoint()
    llm.notify("progress", "reading_incident")
    source = get_source()
    incident = source.get_incident(number)
    if not incident:
        text, spoken = personalize.apologize(
            INCIDENT_NOT_FOUND_TEXT.format(number=number), INCIDENT_NOT_FOUND_SPOKEN
        )
        return _incident_message(text, spoken)

    notes = source.get_work_notes(
        raw_value(incident.get("sys_id")), get_settings().incident_notes_limit
    )
    ctx = build_context(incident, notes)
    turn.checkpoint()
    llm.notify("progress", "drafting")
    result = llm.incident_answer(question, render(ctx))
    turn.checkpoint()
    if result is None:
        (text,) = personalize.apologize(INCIDENT_UNAVAILABLE_TEXT.format(number=number))
        return _incident_message(text)

    spoken = result.spoken or strip_markdown(result.answer)
    spoken = enforce_word_cap(spoken, get_settings().voice_max_words, llm.shorten)
    card = IncidentCard(
        number=ctx.number,
        title=ctx.title,
        state=ctx.state,
        priority=ctx.priority,
        group=ctx.group,
        updated_at=ctx.updated_at,
        teams_involved=result.teams_involved,
        blocking_teams=result.blocking_teams,
    )
    return ChatResponse(
        answer=result.answer,
        spoken=spoken,
        grounded=True,
        sources=[],
        kind="incident",
        incident=card,
    )


def run_active_p1_chat(question: str) -> ChatResponse:
    rows = get_source().get_active_p1s()
    if not rows:
        return _incident_message(NO_ACTIVE_P1_TEXT)
    if len(rows) == 1:
        return run_incident_chat(question, raw_value(rows[0].get("number")))

    lines = [
        f"- **{raw_value(r.get('number'))}**: {raw_value(r.get('short_description'))} "
        f"({label(r.get('assignment_group'))})"
        for r in rows
    ]
    text = f"There are {len(rows)} active P1 incidents. Which one do you want an update on?\n\n"
    # Read the titles out: in a voice conversation the list on screen is not seen. Numbers are
    # left out because they are tiresome to hear; the person can answer by name or position.
    spoken = _spoken_choices(
        f"There are {len(rows)} active P1 incidents", rows, "Which one do you want an update on?"
    )
    return _incident_message(
        text + "\n".join(lines), personalize.addressed(spoken, "clarify"), _choices(rows)
    )


def _describe_filter(state: str, priority: str, group: str, subject: str, plural: bool) -> str:
    """'resolved P2 incidents for Network-Ops matching "payments"' and the like."""
    words = [STATE_FILTER_WORDS.get(state, ""), f"P{priority}" if priority else ""]
    text = " ".join(w for w in words + ["incidents" if plural else "incident"] if w)
    if group:
        text += f" for {group}"
    if subject:
        text += f' matching "{subject}"'
    return text


def _filter_window(state: str) -> str:
    """Resolved and closed incidents are only kept in view for RECENT_DAYS; say so."""
    if state in ("open", "new", "in_progress", "on_hold"):
        return ""
    if state:
        return f" in the last {RECENT_DAYS} days"
    return f" (open, or changed in the last {RECENT_DAYS} days)"


def run_incident_list_chat(
    question: str,
    state: str = "",
    priority: str = "",
    group: str = "",
    subject: str = "",
) -> ChatResponse:
    """List the incidents the person asked for by state, priority, group and subject.

    One match is reported on directly, several are listed with a "which one?" question.
    """
    rows = filter_incidents(get_source().get_recent_incidents(), state, priority, group)
    if subject and rows:
        rows = find_by_name(subject, rows, incident_word=True)
    window = _filter_window(state)
    if not rows:
        what = _describe_filter(state, priority, group, subject, plural=True)
        (text,) = personalize.apologize(NO_LISTED_INCIDENTS_TEXT.format(what=what, window=window))
        return _incident_message(text)
    if len(rows) == 1:
        return run_incident_chat(question, raw_value(rows[0].get("number")))

    shown = rows[:MAX_FILTERED_LISTED]
    lines = []
    for r in shown:
        details = [label(r.get("assignment_group"))]
        details.append(STATE_LABELS.get(raw_value(r.get("state"))) or label(r.get("state")))
        if p := raw_value(r.get("priority")):
            details.append(f"P{p}")
        lines.append(
            f"- **{raw_value(r.get('number'))}**: {raw_value(r.get('short_description'))} "
            f"({', '.join(d for d in details if d)})"
        )
    what = _describe_filter(state, priority, group, subject, plural=True)
    intro = f"I found {len(rows)} {what}{window}"
    text = intro + ". Which one do you want an update on?\n\n" + "\n".join(lines)
    if len(rows) > len(shown):
        text += f"\n\nShowing the {len(shown)} most recently opened."
    # The bracketed window note reads badly aloud; the spoken intro leaves it out.
    spoken_intro = intro if not window.startswith(" (") else f"I found {len(rows)} {what}"
    spoken = _spoken_choices(spoken_intro, rows, "Which one do you want an update on?")
    return _incident_message(text, personalize.addressed(spoken, "clarify"), _choices(shown))


def _short_title(title: str, words: int = 8) -> str:
    parts = title.split()
    return " ".join(parts[:words]) + ("…" if len(parts) > words else "")


MAX_SPOKEN_CHOICES = 3


def _spoken_choices(intro: str, incidents: list[dict], question: str) -> str:
    """"<intro>: <title>; <title>; and N more. <question>", short enough to say in one breath."""
    titles = [
        _short_title(raw_value(i.get("short_description"))) for i in incidents[:MAX_SPOKEN_CHOICES]
    ]
    more = len(incidents) - len(titles)
    listing = "; ".join(titles) + (f"; and {more} more" if more > 0 else "")
    return f"{intro}: {listing}. {question}"


def run_named_incident_chat(
    question: str, search_text: str, incident_word: bool
) -> ChatResponse | None:
    """Find the incident named in `search_text` (by title, service or system) and report on it.

    Returns None when no incident matches, so the caller can carry on. Several equally good
    matches get a list and a question back. `question` is still what the model answers.
    """
    matches = find_by_name(search_text, get_source().get_recent_incidents(), incident_word)
    if not matches:
        return None
    if len(matches) == 1:
        return run_incident_chat(question, raw_value(matches[0].get("number")))

    shown = matches[:MAX_LISTED]
    lines = [
        f"- **{raw_value(m.get('number'))}**: {raw_value(m.get('short_description'))} "
        f"({label(m.get('assignment_group'))})"
        for m in shown
    ]
    text = f"I found {len(matches)} incidents that could match. Which one do you mean?\n\n"
    spoken = _spoken_choices(
        f"I found {len(matches)} incidents that could match", matches, "Which one do you mean?"
    )
    return _incident_message(
        text + "\n".join(lines), personalize.addressed(spoken, "clarify"), _choices(shown)
    )


def _route_by_intent(
    question: str, intent: Intent, incident_context: str | None
) -> ChatResponse | None:
    """Act on the model's routing decision. None means the question is for the knowledge base."""
    if intent.incident_number:
        return run_incident_chat(question, intent.incident_number)
    # A list question ("show me the resolved tickets") is not about the previous incident,
    # even if the model also flags it as a follow-up.
    if intent.kind == "incident_list":
        return run_incident_list_chat(
            question, intent.list_state, intent.list_priority, intent.list_group,
            intent.incident_name,
        )
    # The model can set this and still call the question "knowledge"; trust the reference.
    if intent.about_previous and incident_context:
        return run_incident_chat(question, incident_context)
    if intent.kind == "knowledge":
        return None
    if intent.kind == "p1_list":
        return run_active_p1_chat(question)
    if intent.incident_name:
        named = run_named_incident_chat(question, intent.incident_name, incident_word=True)
        if named:
            return named
        (text,) = personalize.apologize(INCIDENT_NAME_NOT_FOUND_TEXT.format(name=intent.incident_name))
        return _incident_message(text)
    # An incident question that identifies no incident: report the active P1s.
    return run_active_p1_chat(question)


_speculation_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="speculate")


def _speculate(question: str) -> Future | None:
    """Start the KB search for `question` while the routing model is still deciding.

    Most questions are for the KB and need the question as written, so this hides the search
    behind the routing call. `_retrieve` throws the result away when it turns out not to fit.
    """
    s = get_settings()
    if not (s.speculative_retrieval and s.intent_model_id and s.kb_id):
        return None
    return _speculation_pool.submit(kb.retrieve, question)


def _retrieve(query: str, question: str, speculative: Future | None) -> list[kb.Chunk]:
    """Passages for `query`, reusing the speculative search when it was for the same text."""
    if speculative is not None:
        if query.strip().lower() == question.strip().lower():
            return speculative.result()  # raises what a direct call would have raised
        speculative.cancel()
    return kb.retrieve(query)


def run_chat(question: str, incident_context: str | None = None) -> ChatResponse:
    """Answer from live incident data when the question is about an incident, else from the KB.

    An incident number is recognised directly. Otherwise a small model decides whether the
    question is about an incident (by name, or as a follow-up on the previous one,
    `incident_context`), asks for a list of incidents, or is for the knowledge base. If that
    model is off or fails, the knowledge base answers.
    """
    number = extract_incident_number(question)
    if number:
        return run_incident_chat(question, number)

    speculative = _speculate(question)
    try:
        intent = classify_intent(question, incident_context)
    except (BotoCoreError, ClientError) as e:
        log.warning("Intent model failed, answering from the knowledge base: %s", e)
        intent = None
    turn.checkpoint()
    # Without a routing decision (model off, failed or unusable) the KB answers.
    routed = _route_by_intent(question, intent, incident_context) if intent is not None else None
    if routed is not None:
        if speculative is not None:
            speculative.cancel()  # an incident answer: the passages are not needed
        return routed

    # A follow-up such as "tell me more" would retrieve nothing useful on its own.
    query = (intent.standalone_question if intent else "") or question
    log.info("KB search: %r (history turns: %d)", query, conversation.count())
    turn.checkpoint()
    llm.notify("progress", "searching_kb")
    chunks = _retrieve(query, question, speculative)
    turn.checkpoint()  # the search can take a while: do not go on to the model if nobody waits
    # Hard gate: with no relevant passages the model is never called, so it cannot
    # answer from its own knowledge.
    if not chunks:
        return _not_found()

    turn.checkpoint()
    llm.notify("progress", "drafting")
    result = llm.answer(question, chunks)
    turn.checkpoint()
    if not result.found or not result.answer:
        return _not_found()

    spoken = result.spoken or strip_markdown(result.answer)
    spoken = enforce_word_cap(spoken, get_settings().voice_max_words, llm.shorten)

    seen: set[str] = set()
    sources: list[Source] = []
    for c in chunks:
        if c.uri and c.uri not in seen:
            seen.add(c.uri)
            sources.append(Source(name=c.name, uri=c.uri))

    return ChatResponse(answer=result.answer, spoken=spoken, grounded=True, sources=sources)

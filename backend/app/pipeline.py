"""The building blocks the agent's tools are made of: answering from the knowledge base, reporting
on one incident, and listing incidents. Which of them a question needs is decided by the agent
(agent.py), not here.

The grounding rules live here and hold whatever the agent decides: with no relevant passages the
answer model is never called, an answer the model marks as not found is never shown, and an
incident answer is written from the incident's record only.
"""

import logging
from concurrent.futures import Future, ThreadPoolExecutor

from . import answers, kb, llm, personalize, turn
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
from .prompts import (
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
from .voice_limit import enforce_word_cap, with_follow_up

log = logging.getLogger("voice_ai_genie")

MAX_LISTED = 4
# How many incidents a filtered list ("resolved tickets", "P2s") shows on screen.
MAX_FILTERED_LISTED = 10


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
    """Report on incident `number`, read fresh from the incident source."""
    turn.checkpoint()
    llm.notify("progress", "reading_incident")
    incident = get_source().get_incident(number)
    if not incident:
        text, spoken = personalize.apologize(
            INCIDENT_NOT_FOUND_TEXT.format(number=number), INCIDENT_NOT_FOUND_SPOKEN
        )
        return _incident_message(text, spoken)
    return report_on_incident(question, incident)


def _spoken(spoken: str, answer: str, follow_up: str) -> str:
    """The spoken answer within the cap, with the model's follow-up offer added when it fits."""
    limit = get_settings().voice_max_words
    spoken = enforce_word_cap(spoken or strip_markdown(answer), limit, llm.shorten)
    return with_follow_up(spoken, follow_up, limit)


def report_on_incident(
    question: str, incident: dict, continuing: "answers.StoredAnswer | None" = None
) -> ChatResponse | None:
    """Answer `question` from this incident's record and its latest work notes.

    With `continuing` (the person asked to hear more of that earlier answer about this incident),
    the model is told what was already said and says what comes next; None if the record adds
    nothing more. Never None otherwise."""
    source = get_source()
    number = raw_value(incident.get("number"))
    notes = source.get_work_notes(
        raw_value(incident.get("sys_id")), get_settings().incident_notes_limit
    )
    ctx = build_context(incident, notes)
    turn.checkpoint()
    llm.notify("progress", "drafting")
    if continuing:
        result = llm.incident_answer(question, render(ctx), continuing.spoken, continuing.question)
    else:
        result = llm.incident_answer(question, render(ctx))
    turn.checkpoint()
    if result is None:
        if continuing:
            return None
        (text,) = personalize.apologize(INCIDENT_UNAVAILABLE_TEXT.format(number=number))
        return _incident_message(text)

    spoken = _spoken(result.spoken, result.answer, result.follow_up)
    if continuing:
        answers.said_more(continuing, spoken)
    else:
        answers.remember_incident(question, number, spoken, grounded=True)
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


_speculation_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="speculate")


def _speculate(question: str) -> Future | None:
    """Start the KB search for `question` while the agent is still deciding what to do.

    Most questions are for the KB and need the question as written, so this hides the search
    behind the agent's first call. `_retrieve` throws the result away when it turns out not to fit.
    """
    s = get_settings()
    if not (s.speculative_retrieval and s.agent_model_id and s.kb_id):
        return None
    return _speculation_pool.submit(kb.retrieve, question)


def _retrieve(query: str, question: str, speculative: Future | None) -> list[kb.Chunk]:
    """Passages for `query`, reusing the speculative search when it was for the same text."""
    if speculative is not None:
        if query.strip().lower() == question.strip().lower():
            return speculative.result()  # raises what a direct call would have raised
        speculative.cancel()
    return kb.retrieve(query)


def search_kb(query: str, question: str, speculative: Future | None) -> list[kb.Chunk]:
    """Relevant passages for `query`, reusing the early search when it was for the same text."""
    log.info("KB search: %r", query)
    turn.checkpoint()
    llm.notify("progress", "searching_kb")
    chunks = _retrieve(query, question, speculative)
    turn.checkpoint()  # the search can take a while: do not go on to the model if nobody waits
    return chunks


def answer_from_kb(question: str, speculative: Future | None = None) -> ChatResponse:
    """Search the knowledge base for the question as asked and answer from what it finds. Used
    when the agent cannot decide (its model is off or failed)."""
    chunks = search_kb(question, question, speculative)
    return answer_from_passages(question, chunks) or _not_found()


def answer_from_passages(question: str, chunks: list[kb.Chunk]) -> ChatResponse | None:
    """The answer to `question` written from `chunks` only, or None when they do not hold it."""
    # Hard gate: with no relevant passages the model is never called, so it cannot
    # answer from its own knowledge.
    if not chunks:
        return None

    turn.checkpoint()
    llm.notify("progress", "drafting")
    result = llm.answer(question, chunks)
    turn.checkpoint()
    if not result.found or not result.answer:
        return None

    spoken = _spoken(result.spoken, result.answer, result.follow_up)
    answers.remember_kb(question, chunks, spoken, grounded=True)
    return ChatResponse(answer=result.answer, spoken=spoken, grounded=True, sources=_sources(chunks))


def _sources(chunks: list[kb.Chunk]) -> list[Source]:
    seen: set[str] = set()
    sources: list[Source] = []
    for c in chunks:
        if c.uri and c.uri not in seen:
            seen.add(c.uri)
            sources.append(Source(name=c.name, uri=c.uri))
    return sources


def continue_answer(question: str, stored: "answers.StoredAnswer") -> ChatResponse | None:
    """The next part of the person's last grounded answer, or None if its sources hold nothing
    more. It is written from what that answer was built from, never from the stored text: the same
    passages, or the incident read again now. It is grounded only if that answer was."""
    if stored.kind == "incident":
        turn.checkpoint()
        llm.notify("progress", "reading_incident")
        record = get_source().get_incident(stored.incident_number)
        if not record:
            return None
        response = report_on_incident(question, record, continuing=stored)
        if response is not None:
            response.grounded = response.grounded and stored.grounded
        return response

    chunks = stored.chunks()
    # The same gate as every answer: with no passages the answer model is never called.
    if not chunks:
        return None
    turn.checkpoint()
    llm.notify("progress", "drafting")
    result = llm.answer(question, chunks, stored.spoken, stored.question)
    turn.checkpoint()
    if not result.found or not result.answer:
        return None
    spoken = _spoken(result.spoken, result.answer, result.follow_up)
    answers.said_more(stored, spoken)
    return ChatResponse(
        answer=result.answer, spoken=spoken, grounded=stored.grounded, sources=_sources(chunks)
    )


def run_chat(question: str, incident_context: str | None = None) -> ChatResponse:
    """Answer one question. The agent decides how: which tools to use, in what order, and when
    it has its answer. `incident_context` is the incident the previous answer was about."""
    from .agent import run  # agent.py is built on this module

    return run(question, incident_context)

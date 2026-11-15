import logging
import re
from concurrent.futures import Future, ThreadPoolExecutor

from botocore.exceptions import BotoCoreError, ClientError

from . import conversation, kb, llm, personalize, turn
from .config import get_settings
from .incident_sources import IncidentSourceError, get_source
from .incidents import build_context, find_by_name, label, raw_value, render
from .intent import Intent
from .intent import classify as classify_intent
from .prompts import (
    INCIDENT_NAME_NOT_FOUND_TEXT,
    INCIDENT_NOT_FOUND_SPOKEN,
    INCIDENT_NOT_FOUND_TEXT,
    INCIDENT_UNAVAILABLE_TEXT,
    NO_ACTIVE_P1_TEXT,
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
# Questions that only make sense about the incident being discussed.
_FOLLOW_UP_RE = re.compile(
    r"\b(?:resolved|fixed|status|in progress|actions?|what (?:has|have) been done|teams?|"
    r"blocking|blocked|blocker|waiting|eta|assigned|root cause|workaround|escalat\w*|involved|"
    r"how much time|how long (?:will|would|is|until|before|it)|how soon|when (?:will|would|is) (?:it|this|that)|"
    r"time (?:left|to (?:resolve|fix|complete|finish)))\b"
)
_INCIDENT_TOPIC_RE = re.compile(r"\b(?:incidents?|p\s?1s?|outages?)\b")
# Questions worth looking up an incident by name for. Without one of the first group the
# name has to match more strongly (see incidents.find_by_name).
_INCIDENT_WORD_RE = re.compile(r"\b(?:incidents?|issues?|outages?|problems?|tickets?|p\s?1s?)\b")
_NAME_CUE_RE = re.compile(
    _INCIDENT_WORD_RE.pattern
    + r"|\b(?:status|latest|update|resolved|fixed|happening|going on|progress)\b"
)
MAX_LISTED = 4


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


def _route_by_rules(question: str, incident_context: str | None) -> ChatResponse | None:
    """Keyword routing, used when the intent model is off or unavailable."""
    normalized = _normalize(question)
    if _NAME_CUE_RE.search(normalized):
        incident_word = bool(_INCIDENT_WORD_RE.search(normalized))
        try:
            named = run_named_incident_chat(question, question, incident_word)
        except (IncidentSourceError, BotoCoreError, ClientError) as e:
            # A guess that this is about an incident must not break ordinary questions. If
            # the question clearly is about an incident, say that the lookup failed instead.
            if incident_word:
                raise
            log.warning("Incident lookup by name failed: %s", e)
            named = None
        if named:
            return named
    if incident_context and _FOLLOW_UP_RE.search(normalized):
        return run_incident_chat(question, incident_context)
    if _INCIDENT_TOPIC_RE.search(normalized):
        return run_active_p1_chat(question)
    return None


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
    `incident_context`), asks about active P1s, or is for the knowledge base. If that model
    is off or fails, keyword rules make the decision instead.
    """
    number = extract_incident_number(question)
    if number:
        return run_incident_chat(question, number)

    speculative = _speculate(question)
    try:
        intent = classify_intent(question, incident_context)
    except (BotoCoreError, ClientError) as e:
        log.warning("Intent model failed, using keyword routing: %s", e)
        intent = None
    turn.checkpoint()
    if intent is not None:
        routed = _route_by_intent(question, intent, incident_context)
    else:
        routed = _route_by_rules(question, incident_context)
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

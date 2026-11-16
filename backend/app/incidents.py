"""Turn ServiceNow-shaped incident records into text the model can read.

ServiceNow returns scalars as plain strings, references as {"link", "value"}, and with
sysparm_display_value=all every field as {"value", "display_value"}. The helpers here
accept all three, so records from DynamoDB and from the real API go through one path.
"""

import string
from dataclasses import dataclass, field
from datetime import datetime, timezone

STATE_LABELS = {
    "1": "New",
    "2": "In Progress",
    "3": "On Hold",
    "6": "Resolved",
    "7": "Closed",
    "8": "Canceled",
}
PRIORITY_LABELS = {
    "1": "P1 - Critical",
    "2": "P2 - High",
    "3": "P3 - Moderate",
    "4": "P4 - Low",
    "5": "P5 - Planning",
}
HOLD_REASONS = {
    "1": "Awaiting Caller",
    "3": "Awaiting Problem",
    "4": "Awaiting Vendor",
    "5": "Awaiting Change",
}


# The states a person can ask to list incidents by, and the ServiceNow codes each covers.
# A closed incident was resolved first, so "resolved" includes it.
STATE_FILTERS = {
    "open": ("1", "2", "3"),
    "new": ("1",),
    "in_progress": ("2",),
    "on_hold": ("3",),
    "resolved": ("6", "7"),
    "closed": ("7",),
    "canceled": ("8",),
}
STATE_FILTER_WORDS = {
    "open": "open",
    "new": "new",
    "in_progress": "in-progress",
    "on_hold": "on-hold",
    "resolved": "resolved",
    "closed": "closed",
    "canceled": "canceled",
}


def raw_value(f) -> str:
    """The stored value of a field."""
    if isinstance(f, dict):
        return str(f.get("value") or "").strip()
    return "" if f is None else str(f).strip()


def label(f) -> str:
    """The human-readable form of a field (a group name rather than its sys_id)."""
    if isinstance(f, dict):
        return str(f.get("display_value") or f.get("value") or "").strip()
    return "" if f is None else str(f).strip()


@dataclass
class WorkNote:
    at: str
    by: str
    text: str


@dataclass
class IncidentContext:
    number: str
    title: str
    description: str
    state_code: str
    state: str
    priority: str
    group: str
    assigned_to: str
    hold_reason: str
    business_service: str
    configuration_item: str
    opened_at: str
    updated_at: str
    resolved_at: str
    close_code: str
    close_notes: str
    major_incident: str
    change_request: str
    notes: list[WorkNote] = field(default_factory=list)  # oldest first


_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
_TIMESTAMP_LEN = len("2026-01-31 23:59:59")


def _is_timestamp(value: str) -> bool:
    # The length check keeps unpadded values ("2026-1-5 ...") out: strptime accepts them, but
    # they would not compare correctly as strings.
    if len(value) != _TIMESTAMP_LEN:
        return False
    try:
        datetime.strptime(value, _TIMESTAMP_FORMAT)
    except ValueError:
        return False
    return True


def _latest_timestamp(*values: str) -> str:
    """The newest well-formed "YYYY-MM-DD HH:MM:SS" among `values`, or "" if none."""
    return max((v for v in values if _is_timestamp(v)), default="")


def build_context(incident: dict, notes_newest_first: list[dict]) -> IncidentContext:
    state_code = raw_value(incident.get("state"))
    hold_code = raw_value(incident.get("hold_reason"))
    notes = [
        WorkNote(
            at=raw_value(n.get("sys_created_on")),
            by=label(n.get("sys_created_by")),
            text=raw_value(n.get("value")),
        )
        for n in reversed(notes_newest_first)
    ]
    return IncidentContext(
        number=raw_value(incident.get("number")),
        title=raw_value(incident.get("short_description")),
        description=raw_value(incident.get("description")),
        state_code=state_code,
        state=STATE_LABELS.get(state_code) or label(incident.get("state")) or "Unknown",
        priority=PRIORITY_LABELS.get(raw_value(incident.get("priority")))
        or label(incident.get("priority")),
        group=label(incident.get("assignment_group")),
        assigned_to=label(incident.get("assigned_to")),
        hold_reason=(HOLD_REASONS.get(hold_code) or label(incident.get("hold_reason")))
        if state_code == "3"
        else "",
        business_service=label(incident.get("business_service")),
        configuration_item=label(incident.get("cmdb_ci")),
        opened_at=raw_value(incident.get("opened_at")),
        # ServiceNow bumps sys_updated_on whenever a note is added. Rows edited by hand
        # may not, so a newer note counts as the last update too.
        updated_at=_latest_timestamp(
            raw_value(incident.get("sys_updated_on")), *(n.at for n in notes)
        )
        or raw_value(incident.get("sys_updated_on")),
        resolved_at=raw_value(incident.get("resolved_at")),
        close_code=raw_value(incident.get("close_code")),
        close_notes=raw_value(incident.get("close_notes")),
        major_incident=raw_value(incident.get("major_incident_state")),
        change_request=label(incident.get("rfc")),
        notes=notes,
    )


# Words that say nothing about which incident is meant. "outage", "issue" and "latest" are
# in this list because people say them about every incident.
_STOPWORDS = frozenset(
    """a an the and or but if of on in at to for from with by about into over as is are was were
    be been being am do does did has have had it its this that these those there here i me my we
    you your what whats which who whom how when where why can could would should will please
    tell give show get any some all other another one p p1 right now currently current still
    yet just also not no yes ok okay hey genie regarding related named called name
    incident incidents issue issues problem problems ticket tickets outage outages
    status latest update updates resolved resolve fixed fix progress happening going
    team teams action actions taken done blocking blocked waiting involved""".split()
)
_WORD_CHARS = frozenset(string.ascii_lowercase + string.digits)


def _words(text: str) -> list[str]:
    """The runs of a-z and 0-9 in `text` (lowercased); everything else separates words."""
    cleaned = "".join(c if c in _WORD_CHARS else " " for c in text.lower())
    return cleaned.split()


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _tokens(text: str) -> set[str]:
    return {_stem(w) for w in _words(text) if w not in _STOPWORDS}


def find_by_name(question: str, incidents: list[dict], incident_word: bool) -> list[dict]:
    """Incidents that best match what the question names, by title, service or system.

    Returns the top-scoring incidents (several only on an exact tie) or [] when nothing
    matches well enough. A word in the title scores 2, plus 1 if it also names the service,
    configuration item or category; a word only in those fields or the description scores 1.
    Without an explicit incident word ("incident", "issue", "outage"...) in the question the
    bar is higher, so ordinary knowledge-base questions are not mistaken for incident ones.
    """
    wanted = _tokens(question)
    if not wanted:
        return []
    scored = []
    for inc in incidents:
        title = _tokens(raw_value(inc.get("short_description")))
        meta = _tokens(
            " ".join(label(inc.get(k)) for k in ("business_service", "cmdb_ci", "category"))
        )
        desc = _tokens(raw_value(inc.get("description")))
        score = 0
        for t in wanted:
            if t in title:
                score += 2 + (t in meta)
            elif t in meta or t in desc:
                score += 1
        scored.append((score, inc))
    best = max((s for s, _ in scored), default=0)
    if best < (2 if incident_word else 3):
        return []
    return [inc for s, inc in scored if s == best]


def _squash(text: str) -> str:
    return "".join(c for c in text.lower() if c in _WORD_CHARS)


def filter_incidents(
    incidents: list[dict], state: str = "", priority: str = "", group: str = ""
) -> list[dict]:
    """The incidents in `state` (a STATE_FILTERS key), with `priority` ("1".."5") and an
    assignment group containing `group`. An empty filter matches everything."""
    codes = STATE_FILTERS.get(state)
    wanted_group = _squash(group)
    return [
        inc
        for inc in incidents
        if (not codes or raw_value(inc.get("state")) in codes)
        and (not priority or raw_value(inc.get("priority")) == priority)
        and (not wanted_group or wanted_group in _squash(label(inc.get("assignment_group"))))
    ]


def render(ctx: IncidentContext, now: datetime | None = None) -> str:
    """The text block handed to the model. Empty fields are left out."""
    now = now or datetime.now(timezone.utc)
    rows = [
        ("Incident", ctx.number),
        ("Title", ctx.title),
        ("Description", ctx.description),
        ("State", ctx.state),
        ("On hold reason", ctx.hold_reason),
        ("Priority", ctx.priority),
        ("Major incident state", ctx.major_incident),
        ("Assignment group", ctx.group),
        ("Assigned to", ctx.assigned_to),
        ("Business service", ctx.business_service),
        ("Configuration item", ctx.configuration_item),
        ("Related change", ctx.change_request),
        ("Opened (UTC)", ctx.opened_at),
        ("Last updated (UTC)", ctx.updated_at),
        ("Resolved (UTC)", ctx.resolved_at),
        ("Resolution code", ctx.close_code),
        ("Resolution notes", ctx.close_notes),
    ]
    lines = [f"Current time (UTC): {now:%Y-%m-%d %H:%M:%S}"]
    lines += [f"{name}: {value}" for name, value in rows if value]
    if ctx.notes:
        lines.append("Work notes (oldest first):")
        for n in ctx.notes:
            who = " ".join(p for p in (f"[{n.at} UTC]" if n.at else "", f"{n.by}:" if n.by else "") if p)
            lines.append(f"- {who} {n.text}" if who else f"- {n.text}")
    else:
        lines.append("Work notes: none recorded")
    return "\n".join(lines)

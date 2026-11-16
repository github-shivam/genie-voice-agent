"""Local page for editing the DynamoDB incident data (see incident_admin.py).

What it writes is what Genie reports as fact, so every route except /status refuses unless the
setting is on, the source is DynamoDB, the request comes from this machine, and the person is
signed in to an account listed in INCIDENT_ADMIN_USERS. Anyone who can reach the page can sign up,
and behind a reverse proxy on the same machine every visitor looks local, so neither the address
check nor sign-in alone keeps anyone out: the allowlist does.
"""

import logging

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Path, Request

from .auth import optional_user
from .config import get_settings
from .incident_admin import IncidentNotFound, get_editor
from .incident_sources import IncidentSourceError
from .incidents import STATE_LABELS, label, raw_value
from .schemas import (
    AdminIncident,
    AdminIncidentDetail,
    AdminNote,
    AdminStatus,
    IncidentPatch,
    NoteCreate,
)

log = logging.getLogger("voice_ai_genie")

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
NUMBER = Path(pattern=r"^INC\d{7}$", description="Incident number, e.g. INC0010002")

router = APIRouter(prefix="/api/admin")


def admin_usernames(raw: str) -> set[str]:
    """INCIDENT_ADMIN_USERS as a set of lower-case usernames (usernames ignore case)."""
    return {name.strip().lower() for name in raw.split(",") if name.strip()}


def _unavailable(request: Request) -> str:
    """Why the editor cannot be used for this request, or "" if it can."""
    s = get_settings()
    if not s.incident_admin_enabled:
        return "Set INCIDENT_ADMIN_ENABLED=true in backend/.env and restart the backend."
    if s.incident_source.lower() != "dynamodb":
        return "The editor only works with INCIDENT_SOURCE=dynamodb."
    if not request.client or request.client.host not in LOCAL_HOSTS:
        return "The editor only accepts requests from the machine the backend runs on."
    user = optional_user(request)
    if user is None:
        return "Sign in to edit incidents."
    if user.username.lower() not in admin_usernames(s.incident_admin_users):
        return "This account may not edit incidents. Its username must be in INCIDENT_ADMIN_USERS."
    return ""


def require_admin(request: Request) -> None:
    reason = _unavailable(request)
    if reason:
        raise HTTPException(403, reason)


def _incident_view(rec: dict) -> AdminIncident:
    state = raw_value(rec.get("state"))
    return AdminIncident(
        number=raw_value(rec.get("number")),
        sys_id=raw_value(rec.get("sys_id")),
        short_description=raw_value(rec.get("short_description")),
        description=raw_value(rec.get("description")),
        state=state,
        state_label=STATE_LABELS.get(state, state or "Unknown"),
        priority=raw_value(rec.get("priority")),
        hold_reason=raw_value(rec.get("hold_reason")),
        assignment_group=label(rec.get("assignment_group")),
        assigned_to=label(rec.get("assigned_to")),
        close_notes=raw_value(rec.get("close_notes")),
        opened_at=raw_value(rec.get("opened_at")),
        resolved_at=raw_value(rec.get("resolved_at")),
        updated_at=raw_value(rec.get("sys_updated_on")),
        active=raw_value(rec.get("active")) == "true",
    )


def _note_view(rec: dict) -> AdminNote:
    return AdminNote(
        sys_id=raw_value(rec.get("sys_id")),
        element=raw_value(rec.get("element")),
        value=raw_value(rec.get("value")),
        sys_created_on=raw_value(rec.get("sys_created_on")),
        sys_created_by=label(rec.get("sys_created_by")),
    )


def _detail(editor, number: str) -> AdminIncidentDetail:
    incident = editor.get_incident(number)
    if incident is None:
        raise IncidentNotFound(number)
    notes = editor.list_journal(raw_value(incident.get("sys_id")))
    return AdminIncidentDetail(
        incident=_incident_view(incident), notes=[_note_view(n) for n in notes]
    )


def _guarded(fn):
    """Run a DynamoDB operation, turning its failures into responses the page can show."""
    try:
        return fn()
    except IncidentNotFound:
        raise HTTPException(404, "Incident not found")
    except IncidentSourceError as e:
        raise HTTPException(503, str(e))
    except (BotoCoreError, ClientError) as e:
        log.error("Incident editor DynamoDB error: %s", e)
        raise HTTPException(502, "DynamoDB request failed. Check the tables and AWS permissions.")


@router.get("/status", response_model=AdminStatus)
def status(request: Request):
    reason = _unavailable(request)
    return AdminStatus(enabled=not reason, reason=reason)


@router.get("/incidents", response_model=list[AdminIncident], dependencies=[Depends(require_admin)])
def list_incidents():
    return _guarded(lambda: [_incident_view(r) for r in get_editor().list_incidents()])


@router.get(
    "/incidents/{number}", response_model=AdminIncidentDetail, dependencies=[Depends(require_admin)]
)
def get_incident(number: str = NUMBER):
    return _guarded(lambda: _detail(get_editor(), number))


@router.patch(
    "/incidents/{number}", response_model=AdminIncidentDetail, dependencies=[Depends(require_admin)]
)
def update_incident(patch: IncidentPatch, number: str = NUMBER):
    changes = patch.model_dump(exclude_unset=True, exclude_none=True)
    if not changes:
        raise HTTPException(400, "Nothing to change")

    def run():
        editor = get_editor()
        editor.update_incident(number, changes)
        return _detail(editor, number)

    return _guarded(run)


@router.post(
    "/incidents/{number}/notes",
    response_model=AdminIncidentDetail,
    dependencies=[Depends(require_admin)],
)
def add_note(note: NoteCreate, number: str = NUMBER):
    def run():
        editor = get_editor()
        editor.add_note(number, note.value.strip(), note.element, note.by.strip())
        return _detail(editor, number)

    return _guarded(run)

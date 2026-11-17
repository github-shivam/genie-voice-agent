"""Changes to incidents that the agent proposes and the person confirms.

Nothing is written when the agent proposes a change. The proposal is checked against the same rules
as the incident editor (`IncidentPatch`, `NoteCreate`), stored, and shown to the person exactly as it
will be written. It is written only when the person confirms it, by answering the agent (which
decides whether the reply is a yes) or with the Confirm button, and then exactly as stored: the
model cannot change it on the way.

Who may act is decided here, in code, never by the model: the owner account, with
AGENT_ACTIONS_ENABLED on and INCIDENT_SOURCE=dynamodb. For anyone else the agent is not even
offered the tools.

Pending changes live in a DynamoDB table, one per account, so several backend instances share them.
They expire after AGENT_ACTION_TTL_SECS. DynamoDB's TTL removes old items only eventually, so every
read checks the expiry too, and taking one for writing is a conditional delete, so it runs once
even if the button and a spoken "yes" arrive together.
"""

import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import ValidationError

from . import users
from .auth import current_user
from .config import get_settings
from .incident_admin import IncidentNotFound, get_editor
from .incident_sources import IncidentSourceError
from .incidents import HOLD_REASONS, PRIORITY_LABELS, STATE_LABELS, build_context, label, raw_value
from .schemas import (
    ActionChange,
    ActionNote,
    ChatResponse,
    IncidentCard,
    IncidentPatch,
    NoteCreate,
    PendingAction,
)

log = logging.getLogger("voice_ai_genie")

# The fields the agent may change: exactly the incident editor's.
FIELD_LABELS = {
    "state": "State",
    "hold_reason": "On hold reason",
    "priority": "Priority",
    "short_description": "Title",
    "description": "Description",
    "assignment_group": "Assignment group",
    "assigned_to": "Assigned to",
    "close_notes": "Resolution notes",
}
VALUE_LABELS = {"state": STATE_LABELS, "hold_reason": HOLD_REASONS, "priority": PRIORITY_LABELS}
REFERENCE_FIELDS = ("assignment_group", "assigned_to")
NOTE_LABELS = {"work_notes": "work note", "comments": "comment"}
ON_HOLD = "3"
# Shown as who made the change ("sys_updated_by", "sys_created_by"); NoteCreate allows 60 characters.
BY_LIMIT = 60


def _now() -> float:
    """Unix seconds. Replaced in tests."""
    return time.time()


class NotAllowed(Exception):
    pass


class NoPendingAction(Exception):
    """There is no such change waiting: it expired, was already confirmed or cancelled, or
    belongs to someone else."""


class ProposalError(ValueError):
    """The proposed change breaks the editor's rules. The message says why, for the model."""


# --- who is acting ------------------------------------------------------------------------


@dataclass(frozen=True)
class Actor:
    key: str  # the pending-action key: the account id and username together
    username: str
    role: str | None


class _Request:
    """The signed-in person for one chat request, and their pending change once looked up.

    Shared by the agent and the talker (which runs in a copy of the request's context), so the
    table is read at most once per question."""

    def __init__(self, actor: Actor | None):
        self.actor = actor
        self._lock = threading.Lock()
        self._loaded = False
        self._pending: "StoredAction | None" = None

    def pending(self) -> "StoredAction | None":
        with self._lock:
            if not self._loaded:
                self._loaded = True
                try:
                    self._pending = get_store().get(self.actor.key) if allowed(self.actor) else None
                except (BotoCoreError, ClientError) as e:
                    log.warning("Could not read the pending change: %s", e)
                    self._pending = None
            return self._pending

    def set_pending(self, action: "StoredAction | None") -> None:
        with self._lock:
            self._loaded = True
            self._pending = action


_request: ContextVar[_Request | None] = ContextVar("actions_request", default=None)


def actor_for(user: users.User) -> Actor:
    return Actor(key=f"{user.id}:{user.username.lower()}", username=user.username, role=user.role)


@contextmanager
def acting_as(user: users.User | None):
    """Within this block the agent acts for `user` (who may or may not be allowed to change
    anything). Threads started with a copied context see the same person."""
    token = _request.set(_Request(actor_for(user) if user else None))
    try:
        yield
    finally:
        _request.reset(token)


def current_actor() -> Actor | None:
    req = _request.get()
    return req.actor if req else None


def allowed(actor: Actor | None = None) -> bool:
    """Whether the agent may change incidents for this person. A setting and the account decide."""
    actor = actor or current_actor()
    s = get_settings()
    return bool(
        actor
        and actor.role == users.OWNER
        and s.agent_actions_enabled
        and s.incident_source.lower() == "dynamodb"
    )


def pending() -> "StoredAction | None":
    """The change waiting for this person's confirmation, or None."""
    req = _request.get()
    action = req.pending() if req else None
    return action if action and not action.expired() else None


def _remember(action: "StoredAction | None") -> None:
    req = _request.get()
    if req:
        req.set_pending(action)


# --- the store ----------------------------------------------------------------------------


@dataclass
class StoredAction:
    id: str
    user_key: str
    number: str
    patch: dict  # IncidentPatch fields, exactly as they will be written
    note: ActionNote | None
    view: PendingAction  # what the person is shown
    expires_at: int

    def expired(self, now: float | None = None) -> bool:
        return (now if now is not None else _now()) >= self.expires_at

    def to_item(self) -> dict:
        return {
            "user_id": self.user_key,
            "action_id": self.id,
            "number": self.number,
            "patch": json.dumps(self.patch),
            "note": self.note.model_dump_json() if self.note else "",
            "view": self.view.model_dump_json(),
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_item(cls, item: dict) -> "StoredAction":
        note = item.get("note") or ""
        return cls(
            id=str(item["action_id"]),
            user_key=str(item["user_id"]),
            number=str(item["number"]),
            patch=json.loads(item.get("patch") or "{}"),
            note=ActionNote.model_validate_json(note) if note else None,
            view=PendingAction.model_validate_json(item["view"]),
            expires_at=int(item["expires_at"]),  # DynamoDB returns numbers as Decimal
        )


class PendingStore:
    def __init__(self, resource=None, clock=None):
        self._resource = resource
        self.clock = clock or (lambda: _now())

    def _table(self):
        if self._resource is None:
            self._resource = boto3.resource("dynamodb", region_name=get_settings().aws_region)
        return self._resource.Table(get_settings().agent_actions_table)

    def put(self, action: StoredAction) -> None:
        """Save `action`, replacing whatever this person had waiting."""
        self._table().put_item(Item=action.to_item())

    def get(self, user_key: str) -> StoredAction | None:
        item = self._table().get_item(Key={"user_id": user_key}, ConsistentRead=True).get("Item")
        if not item:
            return None
        action = StoredAction.from_item(item)
        return None if action.expired(self.clock()) else action

    def _delete(self, user_key: str, action_id: str, return_old: bool) -> dict | None:
        try:
            resp = self._table().delete_item(
                Key={"user_id": user_key},
                ConditionExpression="action_id = :id AND expires_at > :now",
                ExpressionAttributeValues={":id": action_id, ":now": int(self.clock())},
                ReturnValues="ALL_OLD" if return_old else "NONE",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise
        return resp.get("Attributes") or {}

    def take(self, user_key: str, action_id: str) -> StoredAction | None:
        """Remove and return the action if it is still waiting. Only one caller ever gets it."""
        item = self._delete(user_key, action_id, return_old=True)
        return StoredAction.from_item(item) if item else None

    def cancel(self, user_key: str, action_id: str) -> bool:
        return self._delete(user_key, action_id, return_old=False) is not None


@lru_cache
def get_store() -> PendingStore:
    return PendingStore()


# --- proposing ----------------------------------------------------------------------------


def _shown(field: str, value: str) -> str:
    return VALUE_LABELS.get(field, {}).get(value, value) if value else ""


def _current(record: dict, field: str) -> str:
    """The field's value as the editor compares it: names for references, codes otherwise."""
    value = record.get(field)
    return label(value) if field in REFERENCE_FIELDS else raw_value(value)


def _errors(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(str(p) for p in err['loc']) or 'value'}: {err['msg']}" for err in e.errors())


def card(record: dict) -> IncidentCard:
    """An incident card straight from the record, with no model call."""
    ctx = build_context(record, [])
    return IncidentCard(
        number=ctx.number,
        title=ctx.title,
        state=ctx.state,
        priority=ctx.priority,
        group=ctx.group,
        updated_at=ctx.updated_at,
    )


def describe(action: StoredAction) -> str:
    """One plain line saying exactly what the action would do, for the models to read."""
    view = action.view
    parts = [f"{c.label}: {c.old or 'empty'} -> {c.new or 'empty'}" for c in view.changes]
    if view.note:
        parts.append(f'add a {NOTE_LABELS[view.note.element]}: "{view.note.text}"')
    return f"{view.number} ({view.title}): " + "; ".join(parts)


def build(record: dict, changes: dict | None, note: dict | None, user_key: str) -> StoredAction:
    """Check a proposed change against the editor's rules and the current record.

    Raises ProposalError with a reason the model can act on. Fields that would not change are
    left out; a proposal that changes nothing is an error."""
    changes = {k: v for k, v in (changes or {}).items() if v is not None}
    unknown = sorted(set(changes) - set(FIELD_LABELS))
    if unknown:
        raise ProposalError(
            f"these fields cannot be changed: {', '.join(unknown)}. "
            f"Only {', '.join(FIELD_LABELS)} and a note."
        )
    try:
        patch = IncidentPatch(**{k: str(v).strip() for k, v in changes.items()}).model_dump(
            exclude_unset=True, exclude_none=True
        )
    except ValidationError as e:
        raise ProposalError(_errors(e)) from None
    patch = {k: v for k, v in patch.items() if v != _current(record, k)}

    state = patch.get("state", raw_value(record.get("state")))
    if patch.get("hold_reason") and state != ON_HOLD:
        raise ProposalError("a hold reason can only be set when the state is On Hold (3)")

    note_out = None
    if note and str(note.get("text") or "").strip():
        element = note.get("visibility") or note.get("element") or "work_notes"
        try:
            checked = NoteCreate(value=str(note["text"]).strip(), element=element)
        except ValidationError as e:
            raise ProposalError(f"note: {_errors(e)}") from None
        note_out = ActionNote(text=checked.value, element=checked.element)

    if not patch and not note_out:
        raise ProposalError("nothing would change: every value given is already the current one")

    number = raw_value(record.get("number"))
    expires_at = int(_now()) + max(1, get_settings().agent_action_ttl_secs)
    action_id = uuid.uuid4().hex
    view = PendingAction(
        id=action_id,
        number=number,
        title=raw_value(record.get("short_description")),
        changes=[
            ActionChange(
                field=f,
                label=FIELD_LABELS[f],
                old=_shown(f, _current(record, f)),
                new=_shown(f, v),
            )
            for f, v in patch.items()
        ],
        note=note_out,
        expires_at=expires_at,
    )
    return StoredAction(action_id, user_key, number, patch, note_out, view, expires_at)


def propose(record: dict, changes: dict | None, note: dict | None) -> StoredAction:
    """Check and store a change for the current person to confirm. Nothing is written to the
    incident. Replaces any change they already had waiting."""
    actor = current_actor()
    if not allowed(actor):
        raise NotAllowed
    action = build(record, changes, note, actor.key)
    get_store().put(action)
    _remember(action)
    log.info("Proposed for %s: %s", actor.username, describe(action))
    return action


# --- confirming and cancelling --------------------------------------------------------------


def _by(actor: Actor) -> str:
    return f"genie for {actor.username}"[:BY_LIMIT]


def confirm(action_id: str | None = None) -> tuple[StoredAction, dict]:
    """Write the waiting change, exactly as stored, and return it with the incident as it is now.

    Without `action_id` the change the person has waiting is meant. Raises NoPendingAction when
    there is none (expired, already handled, someone else's), IncidentNotFound when the incident
    has gone, and the usual DynamoDB errors."""
    actor = current_actor()
    if not allowed(actor):
        raise NotAllowed
    if action_id is None:
        waiting = pending()
        if waiting is None:
            raise NoPendingAction
        action_id = waiting.id
    action = get_store().take(actor.key, action_id)
    _remember(None)
    if action is None:
        raise NoPendingAction
    log.info("Confirmed by %s: %s", actor.username, describe(action))
    editor = get_editor()
    if action.patch:
        editor.update_incident(action.number, action.patch, by=_by(actor))
    if action.note:
        editor.add_note(action.number, action.note.text, action.note.element, _by(actor))
    record = editor.get_incident(action.number)
    if record is None:
        raise IncidentNotFound(action.number)
    return action, record


def cancel(action_id: str | None = None) -> bool:
    """Drop the waiting change without writing anything. True if there was one to drop."""
    actor = current_actor()
    if not allowed(actor):
        raise NotAllowed
    if action_id is None:
        waiting = pending()
        if waiting is None:
            return False
        action_id = waiting.id
    dropped = get_store().cancel(actor.key, action_id)
    _remember(None)
    if dropped:
        log.info("Cancelled by %s: change %s", actor.username, action_id)
    return dropped


def _join(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def done_response(action: StoredAction, record: dict) -> ChatResponse:
    """What Genie reports after writing a change without the agent (the Confirm button, or when
    the agent model fails after writing). Built from the stored change, so it says exactly what
    was written."""
    view = action.view
    lines = [f"- **{c.label}**: {c.old or 'empty'} → {c.new or 'empty'}" for c in view.changes]
    did = [f"changed the {c.label.lower()}" for c in view.changes]
    if view.note:
        kind = NOTE_LABELS[view.note.element]
        lines.append(f"- Added a {kind}: {view.note.text}")
        did.append(f"added the {kind}")
    answer = f"Done. I updated {view.number}:\n\n" + "\n".join(lines)
    spoken = f"Done. I {_join(did)} on this incident."
    return ChatResponse(
        answer=answer, spoken=spoken, grounded=True, sources=[], kind="incident", incident=card(record)
    )


# --- the Confirm and Cancel buttons -----------------------------------------------------------

router = APIRouter(prefix="/api/actions")
ACTION_ID = Path(pattern=r"^[0-9a-f]{32}$", description="The id of the proposed change")
GONE = "This change has expired or was already handled. Nothing was written."


def _guard(user: users.User) -> None:
    if not allowed(actor_for(user)):
        raise HTTPException(403, "Changing incidents is not available for this account.")


@router.post("/{action_id}/confirm", response_model=ChatResponse)
def confirm_route(action_id: str = ACTION_ID, user: users.User = Depends(current_user)):
    _guard(user)
    with acting_as(user):
        try:
            action, record = confirm(action_id)
        except NoPendingAction:
            raise HTTPException(404, GONE)
        except IncidentNotFound:
            raise HTTPException(404, "The incident no longer exists.")
        except IncidentSourceError as e:
            raise HTTPException(503, str(e))
        except (BotoCoreError, ClientError) as e:
            log.error("Confirming a change failed: %s", e)
            raise HTTPException(502, "The change could not be written. Please check the incident.")
    return done_response(action, record)


@router.post("/{action_id}/cancel")
def cancel_route(action_id: str = ACTION_ID, user: users.User = Depends(current_user)):
    _guard(user)
    with acting_as(user):
        try:
            dropped = cancel(action_id)
        except (BotoCoreError, ClientError) as e:
            log.error("Cancelling a change failed: %s", e)
            raise HTTPException(502, "The change could not be cancelled. Please try again.")
    if not dropped:
        raise HTTPException(404, GONE)
    return {"ok": True}

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints


class HistoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(max_length=4000)


class ChatRequest(BaseModel):
    # Stripped before the length checks, so a message of only spaces is a 422 and never reaches
    # the router, the Knowledge Base or the model as an empty question.
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    # Incident discussed in the previous answer, so follow-ups need not repeat its number.
    incident_context: str | None = Field(default=None, pattern=r"^INC\d{7}$")
    # Earlier turns, oldest first, so follow-ups such as "tell me more" make sense. The
    # backend keeps only the most recent few (see conversation.py).
    history: list[HistoryTurn] = Field(default_factory=list, max_length=40)
    # A spoken conversation: the talking agent may acknowledge the question, handle small talk
    # and narrate long waits (only on /api/chat/stream).
    voice: bool = False
    # For personalization: questions asked since Genie last used the person's name (the client
    # counts), and the browser's local hour, which
    # decides "good morning" or "good evening".
    since_name: int = Field(default=99, ge=0, le=999)
    local_hour: int | None = Field(default=None, ge=0, le=23)


class Source(BaseModel):
    name: str
    uri: str


class IncidentCard(BaseModel):
    number: str
    title: str
    state: str
    priority: str
    group: str
    updated_at: str
    teams_involved: list[str] = []
    blocking_teams: list[str] = []


class IncidentChoice(BaseModel):
    number: str
    title: str
    group: str = ""


class ActionChange(BaseModel):
    """One field of an incident as it is now and as the proposed change would leave it."""

    field: str
    label: str
    old: str
    new: str


class ActionNote(BaseModel):
    text: str
    element: Literal["work_notes", "comments"]


class PendingAction(BaseModel):
    """A change to an incident that the agent proposed and the person has not confirmed yet.

    It is exactly what will be written on confirmation, so the screen shows this and not the
    model's wording of it."""

    id: str
    number: str
    title: str
    changes: list[ActionChange] = []
    note: ActionNote | None = None
    expires_at: int  # Unix seconds


class ChatResponse(BaseModel):
    answer: str
    spoken: str
    grounded: bool
    sources: list[Source]
    kind: Literal["kb", "incident", "chat"] = "kb"
    incident: IncidentCard | None = None
    # Incidents offered for the person to pick from ("which one?"), so the voice screen can show
    # them while the same list is read out.
    choices: list[IncidentChoice] = []
    # Small talk the talking agent handled itself: "chat". With `repeat` there is nothing new
    # to say; the client plays the previous spoken answer again.
    repeat: bool = False
    # A change the agent proposed: shown with Confirm and Cancel buttons until it is confirmed,
    # cancelled or expires.
    pending_action: PendingAction | None = None


class AdminStatus(BaseModel):
    enabled: bool
    reason: str = ""


class AdminIncident(BaseModel):
    number: str
    sys_id: str
    short_description: str
    description: str
    state: str
    state_label: str
    priority: str
    hold_reason: str
    assignment_group: str
    assigned_to: str
    close_notes: str
    opened_at: str
    resolved_at: str
    updated_at: str
    active: bool


class AdminNote(BaseModel):
    sys_id: str
    element: str
    value: str
    sys_created_on: str
    sys_created_by: str


class AdminIncidentDetail(BaseModel):
    incident: AdminIncident
    notes: list[AdminNote]


class IncidentPatch(BaseModel):
    """Fields the editor may change. Only the ones sent are changed."""

    state: Literal["1", "2", "3", "6", "7", "8"] | None = None
    hold_reason: Literal["", "1", "3", "4", "5"] | None = None
    priority: Literal["1", "2", "3", "4", "5"] | None = None
    short_description: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    assignment_group: str | None = Field(default=None, max_length=80)
    assigned_to: str | None = Field(default=None, max_length=80)
    close_notes: str | None = Field(default=None, max_length=1000)


class NoteCreate(BaseModel):
    value: str = Field(min_length=1, max_length=2000)
    element: Literal["work_notes", "comments"] = "work_notes"
    by: str = Field(default="genie.ui", min_length=1, max_length=60)


class LoginRequest(BaseModel):
    # Length caps only stop huge inputs.
    username: str = Field(max_length=100)
    password: str = Field(max_length=256)


class UserOut(BaseModel):
    name: str
    username: str


class UsageOut(BaseModel):
    # All null for the owner, who has no limit. For the tester: questions allowed per hour, how
    # many are left in the last 60 minutes, and the seconds until the next one frees up (null
    # while none are used).
    limit: int | None = None
    remaining: int | None = None
    resets_in_secs: int | None = None


class GreetingResponse(BaseModel):
    text: str


class TtsRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class SttResponse(BaseModel):
    transcript: str


class SttTokenResponse(BaseModel):
    token: str
    language_code: str | None = None
    keyterms: list[str] = []

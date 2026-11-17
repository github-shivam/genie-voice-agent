import copy

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app import actions, auth, main, pipeline, quota, talker, users
from app.config import Settings
from app.incident_admin import DynamoIncidentEditor
from app.schemas import ChatResponse

OWNER = users.User(id=1, username="Owner.Shivam", name="Shivam", role=users.OWNER)
TESTER = users.User(id=2, username="tester", name="Priya", role=users.TESTER)


class ActionsTable:
    """Just enough of a DynamoDB table for the pending-action store, including its conditions."""

    def __init__(self):
        self.items = {}

    def put_item(self, Item):
        self.items[Item["user_id"]] = copy.deepcopy(Item)

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key["user_id"])
        return {"Item": copy.deepcopy(item)} if item else {}

    def delete_item(self, Key, ConditionExpression, ExpressionAttributeValues, ReturnValues):
        assert ConditionExpression == "action_id = :id AND expires_at > :now"
        item = self.items.get(Key["user_id"])
        values = ExpressionAttributeValues
        if not item or item["action_id"] != values[":id"] or not item["expires_at"] > values[":now"]:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}}, "DeleteItem"
            )
        del self.items[Key["user_id"]]
        return {"Attributes": copy.deepcopy(item)} if ReturnValues == "ALL_OLD" else {}


class Resource:
    def __init__(self, table):
        self.table = table

    def Table(self, name):
        assert name == "genie_agent_actions"
        return self.table


@pytest.fixture
def setup(monkeypatch, dynamo):
    """Actions on, the DynamoDB stand-in with two incidents, and an empty pending-action table."""
    s = Settings(_env_file=None, agent_actions_enabled=True, incident_source="dynamodb")
    monkeypatch.setattr(actions, "get_settings", lambda: s)
    table = ActionsTable()
    clock = [1_000_000.0]
    store = actions.PendingStore(Resource(table), clock=lambda: clock[0])
    monkeypatch.setattr(actions, "get_store", lambda: store)
    monkeypatch.setattr(actions, "_now", lambda: clock[0])
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(actions, "get_editor", lambda: editor)
    monkeypatch.setattr(pipeline, "get_source", lambda: editor)
    return {"settings": s, "table": table, "store": store, "clock": clock, "db": dynamo}


def _record(setup, number="INC0010002"):
    return setup["db"].incidents.get_item({"number": number})["Item"]


def _propose(**changes):
    note = changes.pop("note", None)
    data = {
        "number": "INC0010002",
        "changes": changes,
        "read_back": "I'll make this change. Shall I go ahead?",
        "spoken": "I'll make this change. Shall I go ahead?",
    }
    if note:
        data["note"] = note
    return ("propose_incident_change", data)


# --- who may act --------------------------------------------------------------------------


def test_only_the_owner_with_the_setting_and_dynamodb_may_act(setup, monkeypatch):
    owner, tester = actions.actor_for(OWNER), actions.actor_for(TESTER)
    assert actions.allowed(owner) and not actions.allowed(tester)
    assert not actions.allowed(None)
    for fields in ({"agent_actions_enabled": False}, {"incident_source": "servicenow"}):
        s = Settings(_env_file=None, **{"agent_actions_enabled": True, "incident_source": "dynamodb", **fields})
        monkeypatch.setattr(actions, "get_settings", lambda: s)
        assert not actions.allowed(owner)


@pytest.mark.parametrize("user, enabled", [(OWNER, False), (TESTER, True), (None, True)])
def test_the_agent_is_not_offered_change_tools_without_permission(setup, agent_script, user, enabled):
    setup["settings"].agent_actions_enabled = enabled
    fake = agent_script(("respond", {"reason": "cannot_do", "answer": "Not here.", "spoken": "Not here."}))
    with actions.acting_as(user):
        pipeline.run_chat("add a note to the payments incident saying hello")
    assert not {"propose_incident_change", "confirm_pending_action", "cancel_pending_action"} & set(fake.tools())
    assert "Changing incidents: not available for this user." in fake.text()
    assert setup["table"].items == {}


def test_a_change_tool_the_model_names_anyway_does_nothing(setup, agent_script):
    setup["settings"].agent_actions_enabled = False
    fake = agent_script(_propose(priority="2"), ("respond", {"reason": "cannot_do", "answer": "No.", "spoken": "No."}))
    with actions.acting_as(OWNER):
        pipeline.run_chat("make it P2")
    assert "no tool called" in fake.results(1)[0]
    assert _record(setup)["priority"] == "1"


# --- the store ------------------------------------------------------------------------------


def _stored(setup, user=OWNER, **changes):
    action = actions.build(_record(setup), changes or {"priority": "2"}, None, actions.actor_for(user).key)
    setup["store"].put(action)
    return action


def test_the_store_round_trips_an_action(setup):
    action = _stored(setup)
    got = setup["store"].get(actions.actor_for(OWNER).key)
    assert got.view == action.view and got.patch == {"priority": "2"} and got.id == action.id


def test_an_expired_action_is_ignored_and_cannot_be_taken(setup):
    action = _stored(setup)
    setup["clock"][0] = action.expires_at  # DynamoDB may not have deleted it yet
    key = actions.actor_for(OWNER).key
    assert setup["store"].get(key) is None
    assert setup["store"].take(key, action.id) is None


def test_an_action_is_taken_only_once_and_only_with_its_id(setup):
    action = _stored(setup)
    key = actions.actor_for(OWNER).key
    assert setup["store"].take(key, "0" * 32) is None
    assert setup["store"].take(key, action.id).id == action.id
    assert setup["store"].take(key, action.id) is None


def test_one_person_cannot_reach_anothers_action(setup):
    action = _stored(setup)
    assert setup["store"].get(actions.actor_for(TESTER).key) is None
    assert setup["store"].take(actions.actor_for(TESTER).key, action.id) is None
    assert setup["store"].get(actions.actor_for(OWNER).key) is not None


def test_a_new_proposal_replaces_the_waiting_one(setup):
    _stored(setup, priority="2")
    second = _stored(setup, priority="3")
    assert len(setup["table"].items) == 1
    assert setup["store"].get(actions.actor_for(OWNER).key).id == second.id


# --- checking a proposal --------------------------------------------------------------------


def test_a_proposal_shows_each_field_from_its_current_value(setup):
    action = actions.build(
        _record(setup),
        {"priority": "2", "state": "3", "hold_reason": "4", "assignment_group": "Network-Ops"},
        {"text": "Vendor called back.", "visibility": "comments"},
        "k",
    )
    shown = {c.field: (c.label, c.old, c.new) for c in action.view.changes}
    assert shown == {
        "priority": ("Priority", "P1 - Critical", "P2 - High"),
        "state": ("State", "In Progress", "On Hold"),
        "hold_reason": ("On hold reason", "", "Awaiting Vendor"),
        "assignment_group": ("Assignment group", "Payments-L2", "Network-Ops"),
    }
    assert action.patch == {"priority": "2", "state": "3", "hold_reason": "4", "assignment_group": "Network-Ops"}
    assert (action.view.note.text, action.view.note.element) == ("Vendor called back.", "comments")
    assert action.view.title == "Payments API errors" and action.view.number == "INC0010002"


@pytest.mark.parametrize(
    "changes, note, reason",
    [
        ({"priority": "9"}, None, "priority"),
        ({"state": "4"}, None, "state"),
        ({"sys_id": "x"}, None, "cannot be changed: sys_id"),
        ({"short_description": ""}, None, "short_description"),
        ({"hold_reason": "4"}, None, "only be set when the state is On Hold"),
        ({"priority": "1", "assigned_to": "Marcus Lee"}, None, "nothing would change"),
        ({}, {"text": "x" * 2001}, "note"),
        ({}, {"text": "hi", "visibility": "public"}, "note"),
        ({}, None, "nothing would change"),
    ],
)
def test_proposals_that_break_the_editors_rules_are_refused(setup, changes, note, reason):
    with pytest.raises(actions.ProposalError, match=reason):
        actions.build(_record(setup), changes, note, "k")


def test_values_that_would_not_change_are_left_out(setup):
    action = actions.build(_record(setup), {"priority": "1", "state": "6"}, None, "k")
    assert action.patch == {"state": "6"}


# --- proposing through the agent ---------------------------------------------------------------


def test_the_owner_gets_a_read_back_and_nothing_is_written(setup, agent_script):
    before = copy.deepcopy(setup["db"].incidents.items)
    fake = agent_script(
        _propose(note={"text": "Vendor called back.", "visibility": "work_notes"}, priority="2")
    )
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("lower the payments incident to P2 and note that the vendor called back")
    assert "propose_incident_change" in fake.tools()
    assert "Changing incidents: available for this user, after they confirm." in fake.text()
    assert res.answer == "I'll make this change. Shall I go ahead?" and res.grounded is False
    assert res.kind == "incident" and res.incident.number == "INC0010002"
    stored = setup["store"].get(actions.actor_for(OWNER).key)
    assert res.pending_action == stored.view  # the screen shows exactly what is stored
    assert stored.patch == {"priority": "2"} and stored.note.text == "Vendor called back."
    assert setup["db"].incidents.items == before
    assert len(setup["db"].journal.items) == 3  # the notes from the fixture only


def test_an_invalid_proposal_goes_back_to_the_agent(setup, agent_script):
    fake = agent_script(
        _propose(priority="7"),
        ("respond", {"reason": "other", "answer": "Which priority?", "spoken": "Which priority?"}),
    )
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("set it to P7")
    assert fake.results(1)[0].startswith("Nothing was saved: priority")
    assert res.pending_action is None and setup["table"].items == {}


def test_find_incidents_to_act_shows_the_agent_current_values(setup, agent_script):
    fake = agent_script(
        ("find_incidents", {"purpose": "act", "name": "payments"}),
        _propose(priority="2"),
    )
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("make the payments one a P2")
    shown = fake.results(1)[0]
    assert "INC0010002: Payments API errors (In Progress, P1 - Critical, group Payments-L2" in shown
    assert res.pending_action.changes[0].new == "P2 - High"


# --- confirming and cancelling through the agent ------------------------------------------------


def _waiting(setup, **changes):
    with actions.acting_as(OWNER):
        return actions.propose(_record(setup), changes or {"priority": "2"}, {"text": "Vendor called back."})


def test_yes_writes_exactly_the_stored_change_and_reports_it(setup, agent_script):
    action = _waiting(setup)
    fake = agent_script(
        ("confirm_pending_action", {}),
        ("respond", {"reason": "done", "answer": "Done: it is now P2 with your note.", "spoken": "Done."}),
    )
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("yes go ahead")
    assert "confirm_pending_action" in fake.tools() and "cancel_pending_action" in fake.tools()
    assert "A change is waiting for the user's confirmation (expires in 120 seconds)" in fake.text()
    assert "Priority: P1 - Critical -> P2 - High" in fake.text()
    assert fake.results(1)[0].startswith("Written: INC0010002")
    record = _record(setup)
    assert record["priority"] == "2" and record["sys_updated_by"] == "genie for Owner.Shivam"
    notes = [n for n in setup["db"].journal.items.values() if n["value"] == "Vendor called back."]
    assert len(notes) == 1 and notes[0]["element"] == "work_notes"
    assert notes[0]["sys_created_by"] == "genie for Owner.Shivam"
    assert res.answer == "Done: it is now P2 with your note."
    assert res.incident.number == "INC0010002" and res.incident.priority == "P2 - High"
    assert setup["table"].items == {}
    assert action.patch == {"priority": "2"}


def test_no_cancels_and_writes_nothing(setup, agent_script):
    _waiting(setup)
    agent_script(
        ("cancel_pending_action", {}),
        ("respond", {"reason": "other", "answer": "Okay, I won't change it.", "spoken": "Okay."}),
    )
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("no, leave it")
    assert res.answer == "Okay, I won't change it."
    assert setup["table"].items == {} and _record(setup)["priority"] == "1"


def test_asking_for_something_different_replaces_the_waiting_change(setup, agent_script):
    first = _waiting(setup)
    agent_script(_propose(priority="3"))
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("actually make it P3 instead")
    stored = setup["store"].get(actions.actor_for(OWNER).key)
    assert stored.id != first.id and stored.patch == {"priority": "3"}
    assert res.pending_action.id == stored.id
    assert _record(setup)["priority"] == "1"


def test_an_unrelated_question_cancels_first_even_when_asked_in_the_same_step(setup, monkeypatch, agent_script):
    _waiting(setup)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    agent_script(
        [("search_knowledge_base", {"query": "what is barge-in?"}), ("cancel_pending_action", {})],
        ("respond", {"reason": "not_found", "answer": "No.", "spoken": "No."}),
    )
    with actions.acting_as(OWNER):
        pipeline.run_chat("what is barge-in?")
    assert setup["table"].items == {} and _record(setup)["priority"] == "1"


def test_a_reply_that_asks_again_keeps_the_waiting_change_on_screen(setup, agent_script):
    action = _waiting(setup)
    agent_script(("respond", {"reason": "clarify", "answer": "Shall I go ahead?", "spoken": "Shall I go ahead?"}))
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("hmm")
    assert res.pending_action.id == action.id


def test_after_confirming_the_reply_has_no_waiting_change(setup, agent_script):
    _waiting(setup)
    agent_script(("confirm_pending_action", {}), ("respond", {"reason": "done", "answer": "Done.", "spoken": "Done."}))
    with actions.acting_as(OWNER):
        assert pipeline.run_chat("yes").pending_action is None


def test_a_change_that_expired_is_not_written(setup, agent_script):
    action = _waiting(setup)
    with actions.acting_as(OWNER):
        assert actions.pending() is not None
    setup["clock"][0] = action.expires_at + 1
    fake = agent_script(("respond", {"reason": "other", "answer": "That change expired.", "spoken": "It expired."}))
    with actions.acting_as(OWNER):
        pipeline.run_chat("yes")
    assert "confirm_pending_action" not in fake.tools()  # nothing is waiting any more
    assert _record(setup)["priority"] == "1"


def test_confirming_when_the_change_was_already_handled_writes_nothing(setup, agent_script):
    action = _waiting(setup)
    fake = agent_script(
        ("confirm_pending_action", {}),
        ("respond", {"reason": "other", "answer": "Already handled.", "spoken": "Already handled."}),
    )
    with actions.acting_as(OWNER):
        actions.pending()  # looked up at the start of the turn
        setup["store"].take(actions.actor_for(OWNER).key, action.id)  # the button got there first
        pipeline.run_chat("yes")
    assert fake.results(1)[0].startswith("No change is waiting any more")
    assert _record(setup)["priority"] == "1"


def test_when_the_model_fails_after_writing_the_write_is_still_reported(setup, agent_script):
    _waiting(setup)
    agent_script(
        ("confirm_pending_action", {}),
        ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "Converse"),
    )
    with actions.acting_as(OWNER):
        res = pipeline.run_chat("yes")
    assert res.answer.startswith("Done. I updated INC0010002")
    assert "**Priority**: P1 - Critical → P2 - High" in res.answer
    assert res.spoken == "Done. I changed the priority and added the work note on this incident."


# --- the talker -----------------------------------------------------------------------------


def test_the_talker_is_told_about_the_waiting_change(setup, monkeypatch):
    _waiting(setup)
    seen = {}

    class Fake:
        def converse(self, **kwargs):
            seen["text"] = kwargs["messages"][0]["content"][0]["text"]
            block = {"toolUse": {"name": "talk", "input": {"category": "action_reply", "ack": "Okay."}}}
            return {"output": {"message": {"content": [block]}}}

    monkeypatch.setattr(talker, "_client", lambda: Fake())
    with actions.acting_as(OWNER):
        result = talker.classify_turn("yes thanks")
    assert result == talker.TalkerTurn("action_reply", "Okay.")
    assert "A change is waiting for the user's confirmation: INC0010002" in seen["text"]


# --- the Confirm and Cancel buttons -----------------------------------------------------------


@pytest.fixture
def client(setup, monkeypatch):
    def as_user(user):
        overrides = {quota.chat_guard: lambda: user, quota.speech_guard: lambda: None, auth.current_user: lambda: user}
        monkeypatch.setattr(main.app, "dependency_overrides", overrides)
        return TestClient(main.app)

    return as_user


def test_the_confirm_button_writes_the_change_once(setup, client):
    action = _waiting(setup)
    api = client(OWNER)
    res = api.post(f"/api/actions/{action.id}/confirm")
    assert res.status_code == 200
    body = ChatResponse.model_validate(res.json())
    assert body.kind == "incident" and body.incident.priority == "P2 - High"
    assert _record(setup)["priority"] == "2"
    again = api.post(f"/api/actions/{action.id}/confirm")
    assert again.status_code == 404 and "Nothing was written" in again.json()["detail"]


def test_the_cancel_button_drops_the_change(setup, client):
    action = _waiting(setup)
    api = client(OWNER)
    assert api.post(f"/api/actions/{action.id}/cancel").json() == {"ok": True}
    assert api.post(f"/api/actions/{action.id}/confirm").status_code == 404
    assert _record(setup)["priority"] == "1"


def test_the_buttons_refuse_other_accounts_and_unknown_ids(setup, client):
    action = _waiting(setup)
    assert client(TESTER).post(f"/api/actions/{action.id}/confirm").status_code == 403
    assert client(OWNER).post(f"/api/actions/{'f' * 32}/confirm").status_code == 404
    assert client(OWNER).post("/api/actions/not-an-id/confirm").status_code == 422
    assert _record(setup)["priority"] == "1"


def test_confirming_after_the_incident_was_deleted(setup, client):
    action = _waiting(setup)
    del setup["db"].incidents.items[("INC0010002",)]
    res = client(OWNER).post(f"/api/actions/{action.id}/confirm")
    assert res.status_code == 404 and "no longer exists" in res.json()["detail"]

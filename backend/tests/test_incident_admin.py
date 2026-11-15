from datetime import datetime, timezone

import pytest

from app import incident_admin
from app.incident_admin import (
    DEFAULT_CLOSE_CODE,
    DynamoIncidentEditor,
    IncidentNotFound,
    state_changes,
)
from app.incident_sources import IncidentSourceError

NOW = datetime(2026, 10, 27, 9, 15, 0, tzinfo=timezone.utc)
STAMP = "2026-10-27 09:15:00"


@pytest.fixture
def editor(dynamo):
    return DynamoIncidentEditor(dynamo)


def test_no_side_effects_when_state_is_unchanged():
    assert state_changes("2", {"state": "2"}, NOW) == {}


def test_resolving_sets_resolved_at_and_a_default_close_code():
    assert state_changes("6", {"state": "2"}, NOW) == {
        "active": "true",
        "resolved_at": STAMP,
        "closed_at": "",
        "close_code": DEFAULT_CLOSE_CODE,
    }


def test_resolving_keeps_an_existing_close_code():
    changes = state_changes("6", {"state": "2", "close_code": "Workaround"}, NOW)
    assert "close_code" not in changes and changes["resolved_at"] == STAMP


def test_closing_deactivates_and_fills_a_missing_resolved_at():
    assert state_changes("7", {"state": "6", "resolved_at": "2026-10-26 08:00:00"}, NOW) == {
        "active": "false",
        "closed_at": STAMP,
    }
    assert state_changes("7", {"state": "2"}, NOW)["resolved_at"] == STAMP


def test_canceling_deactivates():
    assert state_changes("8", {"state": "1"}, NOW) == {"active": "false", "closed_at": STAMP}


def test_reopening_clears_the_resolution():
    assert state_changes("2", {"state": "6"}, NOW) == {
        "active": "true",
        "resolved_at": "",
        "closed_at": "",
        "close_code": "",
    }


def test_update_resolves_an_incident_like_servicenow(editor, dynamo):
    rec = editor.update_incident("INC0010002", {"state": "6", "close_notes": "Rolled back."}, NOW)
    assert rec["state"] == "6" and rec["close_notes"] == "Rolled back."
    assert (rec["active"], rec["resolved_at"], rec["close_code"]) == (
        "true",
        STAMP,
        DEFAULT_CLOSE_CODE,
    )
    assert (rec["sys_updated_on"], rec["sys_updated_by"]) == (STAMP, "genie.ui")
    assert dynamo.incidents.items[("INC0010002",)] == rec  # stored, not just returned
    assert rec["short_description"] == "Payments API errors"  # untouched fields survive


def test_update_group_and_assignee_by_name_stores_references(editor):
    rec = editor.update_incident(
        "INC0010002", {"assignment_group": "Database-Ops", "assigned_to": ""}, NOW
    )
    group = rec["assignment_group"]
    assert group["display_value"] == "Database-Ops"
    assert group["link"].endswith(f"/sys_user_group/{group['value']}")
    assert rec["assigned_to"] == ""


def test_hold_reason_is_kept_only_while_on_hold(editor):
    held = editor.update_incident("INC0010002", {"state": "3", "hold_reason": "5"}, NOW)
    assert (held["state"], held["hold_reason"]) == ("3", "5")
    still_held = editor.update_incident("INC0010002", {"hold_reason": "4"}, NOW)
    assert still_held["hold_reason"] == "4"
    resumed = editor.update_incident("INC0010002", {"state": "2"}, NOW)
    assert resumed["hold_reason"] == ""
    assert editor.update_incident("INC0010002", {"hold_reason": "4"}, NOW)["hold_reason"] == ""


def test_editing_other_fields_does_not_disturb_the_resolution(editor):
    editor.update_incident("INC0010002", {"state": "6"}, NOW)
    later = datetime(2026, 10, 27, 11, 0, 0, tzinfo=timezone.utc)
    rec = editor.update_incident("INC0010002", {"short_description": "Payments API errors (fixed)"}, later)
    assert rec["resolved_at"] == STAMP and rec["sys_updated_on"] == "2026-10-27 11:00:00"


def test_update_unknown_incident(editor):
    with pytest.raises(IncidentNotFound):
        editor.update_incident("INC0099999", {"state": "6"}, NOW)


def test_update_does_not_create_an_incident_that_vanished_mid_edit(editor, dynamo):
    stale = dict(dynamo.incidents.items[("INC0010002",)])
    editor.get_incident = lambda number: stale
    del dynamo.incidents.items[("INC0010002",)]  # deleted after it was read
    with pytest.raises(IncidentNotFound):
        editor.update_incident("INC0010002", {"state": "6"}, NOW)
    assert ("INC0010002",) not in dynamo.incidents.items


def test_add_note_creates_a_servicenow_shaped_journal_row(editor, dynamo):
    note = editor.add_note("INC0010002", "Rollback complete.", "work_notes", "kenji", NOW)
    assert note["element_id"] == "sys2" and note["element"] == "work_notes"
    assert note["sys_created_on"] == STAMP and note["sys_created_by"] == "kenji"
    assert note["sort_key"] == f"{STAMP}#{note['sys_id']}"
    assert dynamo.journal.items[("sys2", note["sort_key"])] == note
    incident = dynamo.incidents.items[("INC0010002",)]
    assert (incident["sys_updated_on"], incident["sys_updated_by"]) == (STAMP, "kenji")


def test_two_notes_in_the_same_second_both_survive(editor, dynamo):
    editor.add_note("INC0010002", "one", "work_notes", "a", NOW)
    editor.add_note("INC0010002", "two", "work_notes", "a", NOW)
    assert len([k for k in dynamo.journal.items if k[0] == "sys2"]) == 5


def test_add_note_to_unknown_incident_writes_nothing(editor, dynamo):
    before = dict(dynamo.journal.items)
    with pytest.raises(IncidentNotFound):
        editor.add_note("INC0099999", "x", "work_notes", "a", NOW)
    assert dynamo.journal.items == before


def test_list_incidents_returns_everything_newest_first(editor):
    assert [i["number"] for i in editor.list_incidents()] == ["INC0010002", "INC0010003"]


def test_list_journal_has_notes_and_comments_newest_first(editor):
    rows = editor.list_journal("sys2")
    assert [r["value"] for r in rows] == [
        "Rollback started.",
        "We are aware of the issue.",
        "Bridge opened.",
    ]
    assert editor.list_journal("nobody") == []


def test_a_note_added_by_the_editor_is_what_the_assistant_reads(editor, dynamo):
    editor.add_note("INC0010002", "Vendor confirmed the fix.", "work_notes", "kenji", NOW)
    editor.update_incident("INC0010002", {"state": "6"}, NOW)
    # Reading back through the same source the chat uses.
    notes = editor.get_work_notes("sys2", 10)
    assert notes[0]["value"] == "Vendor confirmed the fix."
    assert [n["element"] for n in notes] == ["work_notes"] * 3  # comment excluded
    assert editor.get_incident("INC0010002")["state"] == "6"


def test_editor_refuses_other_sources(monkeypatch):
    monkeypatch.setattr(
        incident_admin, "get_settings", lambda: type("S", (), {"incident_source": "servicenow"})()
    )
    incident_admin.get_editor.cache_clear()
    with pytest.raises(IncidentSourceError):
        incident_admin.get_editor()
    incident_admin.get_editor.cache_clear()

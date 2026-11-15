from datetime import datetime, timezone

import pytest

from app.incidents import build_context, find_by_name, label, raw_value, render
from app.seed_data import load_seed

NOW = datetime(2026, 10, 26, 15, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def seed():
    incidents, journal = load_seed(NOW)
    by_number = {i["number"]: i for i in incidents}

    def context(number):
        inc = by_number[number]
        notes = sorted(
            (j for j in journal if j["element_id"] == inc["sys_id"] and j["element"] == "work_notes"),
            key=lambda j: j["sort_key"],
            reverse=True,
        )
        return build_context(inc, notes)

    return context


def test_field_helpers_accept_all_servicenow_shapes():
    assert raw_value("2") == "2"
    assert raw_value({"link": "x", "value": "abc"}) == "abc"
    assert raw_value({"value": "3", "display_value": "On Hold"}) == "3"
    assert label({"link": "x", "value": "abc", "display_value": "Payments-L2"}) == "Payments-L2"
    assert label({"value": "abc"}) == "abc"
    assert raw_value(None) == "" and label(None) == ""


def test_seed_is_servicenow_shaped():
    incidents, journal = load_seed(NOW)
    inc = next(i for i in incidents if i["number"] == "INC0010002")
    assert inc["priority"] == "1" and inc["active"] == "true"
    assert inc["opened_at"] == "2026-10-26 12:30:00"
    assert set(inc["assignment_group"]) == {"link", "value", "display_value"}
    assert all(isinstance(v, (str, dict)) for v in inc.values())
    assert any(j["element"] == "comments" for j in journal)
    assert all(j["sort_key"].startswith(j["sys_created_on"]) for j in journal)


def test_resolved_incident(seed):
    ctx = seed("INC0010001")
    assert ctx.state == "Resolved"
    assert ctx.priority == "P2 - High"
    assert ctx.hold_reason == ""
    assert "connection pool" in ctx.close_notes
    assert [n.at for n in ctx.notes] == sorted(n.at for n in ctx.notes)  # oldest first


def test_on_hold_incident_has_hold_reason_and_blocker_in_notes(seed):
    ctx = seed("INC0010003")
    assert ctx.state == "On Hold"
    assert ctx.hold_reason == "Awaiting Vendor"
    assert any("solution architect" in n.text for n in ctx.notes)


def test_comments_are_not_work_notes(seed):
    ctx = seed("INC0010002")
    assert len(ctx.notes) == 6
    assert all("aware that some card payments" not in n.text for n in ctx.notes)
    assert ctx.change_request == "CHG0030411"


def test_new_note_counts_as_the_last_update_even_if_sys_updated_on_is_stale():
    incident = {"number": "INC1", "sys_updated_on": "2026-10-26 10:00:00"}
    notes = [
        {"value": "added in console", "sys_created_on": "2026-10-26 14:30:00"},
        {"value": "older", "sys_created_on": "2026-10-26 09:00:00"},
    ]
    assert build_context(incident, notes).updated_at == "2026-10-26 14:30:00"


def test_updated_at_ignores_malformed_note_times_and_keeps_record_time():
    incident = {"number": "INC1", "sys_updated_on": "2026-10-26 10:00:00"}
    notes = [{"value": "x", "sys_created_on": "yesterday"}, {"value": "y"}]
    assert build_context(incident, notes).updated_at == "2026-10-26 10:00:00"
    assert build_context({"number": "INC1"}, notes).updated_at == ""


def test_hand_added_note_missing_time_and_author_still_renders_cleanly():
    ctx = build_context({"number": "INC1"}, [{"value": "Vendor confirmed the fix."}])
    text = render(ctx, NOW)
    assert "- Vendor confirmed the fix." in text
    assert "UTC] :" not in text and "[ UTC]" not in text


def test_numeric_values_typed_in_the_console_are_read():
    from decimal import Decimal

    ctx = build_context({"number": "INC1", "state": Decimal("6"), "priority": Decimal("1")}, [])
    assert (ctx.state, ctx.priority) == ("Resolved", "P1 - Critical")


def test_incident_without_notes(seed):
    ctx = seed("INC0010005")
    assert ctx.notes == []
    assert "Work notes: none recorded" in render(ctx, NOW)


@pytest.mark.parametrize(
    "question, incident_word, expected",
    [
        ("What's the status of the payments outage?", True, ["INC0010002"]),
        ("Tell me about the payment API errors", True, ["INC0010002"]),
        ("Is the VPN issue resolved?", True, ["INC0010004"]),
        ("What is happening with the VPN?", False, ["INC0010004"]),
        ("Any update on the customer portal login problem?", True, ["INC0010001"]),
        ("latest on the order sync incident", True, ["INC0010003"]),
        ("what's going on with the warehouse sync", False, ["INC0010003"]),
        ("how is the reporting dashboard slowness?", False, ["INC0010005"]),
        ("What's the latest on the incident?", True, []),
        ("What's the latest in speech recognition errors?", False, []),
        ("How does text to speech work?", False, []),
    ],
)
def test_find_by_name(question, incident_word, expected):
    incidents, _ = load_seed(NOW)
    found = find_by_name(question, incidents, incident_word)
    assert [i["number"] for i in found] == expected


def test_find_by_name_returns_all_exact_ties():
    a = {"number": "A", "short_description": "Checkout page slow"}
    b = {"number": "B", "short_description": "Checkout API timing out"}
    c = {"number": "C", "short_description": "Login broken"}
    assert [i["number"] for i in find_by_name("the checkout issue", [a, b, c], True)] == ["A", "B"]


def test_find_by_name_matches_service_and_system_fields():
    inc = {
        "number": "A",
        "short_description": "Intermittent failures",
        "business_service": {"display_value": "Payments"},
        "cmdb_ci": {"display_value": "card-gateway-prod"},
    }
    assert find_by_name("problem with the card gateway", [inc], True) == [inc]


def test_render_skips_empty_fields_and_lists_notes_oldest_first(seed):
    text = render(seed("INC0010004"), NOW)
    assert text.startswith("Current time (UTC): 2026-10-26 15:00:00")
    assert "Resolved (UTC)" not in text and "On hold reason" not in text
    assert "Assignment group: Network-Ops" in text
    assert text.index("certificates expired") < text.index("Identity-Team is working")

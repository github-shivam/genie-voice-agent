import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app import admin, main
from app.incident_admin import DynamoIncidentEditor
from app.incident_sources import IncidentSourceError

from .helpers import OWNER, TESTER, login


def _settings(enabled=True, source="dynamodb"):
    return type("S", (), {"incident_admin_enabled": enabled, "incident_source": source})()


def _client(host="127.0.0.1", who=OWNER):
    """A browser at `host`, signed in as `who` (OWNER or TESTER), or nobody when `who` is None."""
    client = TestClient(main.app, client=(host, 1))
    if who is not None:
        login(client, who)
    return client


@pytest.fixture(autouse=True)
def _accounts(accounts):
    return accounts


@pytest.fixture
def api(monkeypatch, dynamo):
    """Editor enabled, the owner signed in on this machine, backed by the in-memory tables."""
    client = _client()
    monkeypatch.setattr(admin, "get_settings", lambda: _settings())
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(admin, "get_editor", lambda: editor)
    return client


def test_status_explains_why_the_editor_is_unavailable(monkeypatch):
    local = _client()
    remote = _client("203.0.113.9")
    nobody = _client(who=None)
    tester = _client(who=TESTER)

    monkeypatch.setattr(admin, "get_settings", lambda: _settings(enabled=False))
    body = local.get("/api/admin/status").json()
    assert body["enabled"] is False and "INCIDENT_ADMIN_ENABLED=true" in body["reason"]

    monkeypatch.setattr(admin, "get_settings", lambda: _settings(source="servicenow"))
    assert "INCIDENT_SOURCE=dynamodb" in local.get("/api/admin/status").json()["reason"]

    monkeypatch.setattr(admin, "get_settings", lambda: _settings())
    assert local.get("/api/admin/status").json() == {"enabled": True, "reason": ""}
    assert tester.get("/api/admin/status").json() == {
        "enabled": False,
        "reason": "Only the owner account may edit incidents.",
    }
    body = remote.get("/api/admin/status").json()
    assert body["enabled"] is False and "machine the backend runs on" in body["reason"]
    assert nobody.get("/api/admin/status").json() == {
        "enabled": False,
        "reason": "Sign in to edit incidents.",
    }


@pytest.mark.parametrize(
    "request_args",
    [
        ("get", "/api/admin/incidents", {}),
        ("get", "/api/admin/incidents/INC0010002", {}),
        ("patch", "/api/admin/incidents/INC0010002", {"json": {"state": "6"}}),
        ("post", "/api/admin/incidents/INC0010002/notes", {"json": {"value": "x"}}),
    ],
)
@pytest.mark.parametrize("why", ["disabled", "remote", "wrong source", "nobody", "tester"])
def test_every_editor_route_is_refused_unless_enabled_local_dynamodb_and_the_owner(
    monkeypatch, dynamo, request_args, why
):
    method, url, kwargs = request_args
    who = {"nobody": None, "tester": TESTER}.get(why, OWNER)
    client = _client("203.0.113.9" if why == "remote" else "127.0.0.1", who=who)
    monkeypatch.setattr(
        admin,
        "get_settings",
        lambda: _settings(
            enabled=why != "disabled",
            source="servicenow" if why == "wrong source" else "dynamodb",
        ),
    )
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(admin, "get_editor", lambda: editor)
    before = {n: dict(t.items) for n, t in dynamo.tables.items()}
    assert getattr(client, method)(url, **kwargs).status_code == 403
    assert {n: t.items for n, t in dynamo.tables.items()} == before  # nothing was written


def test_list_incidents(api):
    rows = api.get("/api/admin/incidents").json()
    assert [r["number"] for r in rows] == ["INC0010002", "INC0010003"]
    first = rows[0]
    assert (first["state_label"], first["assignment_group"], first["active"]) == (
        "In Progress",
        "Payments-L2",
        True,
    )


def test_get_incident_with_notes_newest_first(api):
    body = api.get("/api/admin/incidents/INC0010002").json()
    assert body["incident"]["short_description"] == "Payments API errors"
    assert [n["value"] for n in body["notes"]] == [
        "Rollback started.",
        "We are aware of the issue.",
        "Bridge opened.",
    ]
    assert body["notes"][1]["element"] == "comments"


def test_unknown_incident_is_404_and_bad_number_is_422(api):
    assert api.get("/api/admin/incidents/INC0099999").status_code == 404
    assert api.get("/api/admin/incidents/not-a-number").status_code == 422
    assert api.patch("/api/admin/incidents/INC0099999", json={"state": "6"}).status_code == 404
    assert api.post("/api/admin/incidents/INC0099999/notes", json={"value": "x"}).status_code == 404


def test_patch_changes_only_what_was_sent_and_returns_the_new_record(api, dynamo):
    res = api.patch("/api/admin/incidents/INC0010002", json={"state": "6", "close_notes": "Fixed."})
    assert res.status_code == 200
    inc = res.json()["incident"]
    assert (inc["state"], inc["state_label"], inc["close_notes"]) == ("6", "Resolved", "Fixed.")
    assert inc["resolved_at"] != "" and inc["assignment_group"] == "Payments-L2"
    stored = dynamo.incidents.items[("INC0010002",)]
    assert stored["state"] == "6" and stored["sys_updated_by"] == "genie.ui"


def test_patch_can_set_an_empty_hold_reason_and_group_name(api):
    res = api.patch("/api/admin/incidents/INC0010003", json={"hold_reason": "", "assignment_group": "Vendor-Mgmt"})
    inc = res.json()["incident"]
    assert inc["hold_reason"] == "" and inc["assignment_group"] == "Vendor-Mgmt"


@pytest.mark.parametrize(
    "body",
    [{"state": "9"}, {"priority": "0"}, {"hold_reason": "2"}, {"short_description": ""}, {"state": 6.5}],
)
def test_patch_rejects_invalid_values(api, body):
    assert api.patch("/api/admin/incidents/INC0010002", json=body).status_code == 422


def test_patch_with_nothing_to_change_is_400(api):
    assert api.patch("/api/admin/incidents/INC0010002", json={}).status_code == 400


def test_unknown_fields_cannot_be_written(api, dynamo):
    res = api.patch("/api/admin/incidents/INC0010002", json={"number": "INC0000001", "sys_id": "x"})
    assert res.status_code == 400
    assert dynamo.incidents.items[("INC0010002",)]["sys_id"] == "sys2"


def test_add_note(api, dynamo):
    res = api.post(
        "/api/admin/incidents/INC0010002/notes", json={"value": "  Vendor engaged.  ", "by": "kenji"}
    )
    assert res.status_code == 200
    newest = res.json()["notes"][0]
    assert (newest["value"], newest["element"], newest["sys_created_by"]) == (
        "Vendor engaged.",
        "work_notes",
        "kenji",
    )
    assert res.json()["incident"]["updated_at"] == newest["sys_created_on"]


def test_add_comment(api):
    res = api.post("/api/admin/incidents/INC0010002/notes", json={"value": "Update", "element": "comments"})
    assert res.json()["notes"][0]["element"] == "comments"


@pytest.mark.parametrize(
    "body", [{"value": ""}, {"value": "x" * 2001}, {"value": "x", "element": "other"}, {"value": "x", "by": ""}]
)
def test_add_note_rejects_invalid_input(api, body):
    assert api.post("/api/admin/incidents/INC0010002/notes", json=body).status_code == 422


def test_dynamodb_failures_become_a_readable_502(api, monkeypatch):
    def boom(*args, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "UpdateItem")

    monkeypatch.setattr(DynamoIncidentEditor, "update_incident", boom)
    res = api.patch("/api/admin/incidents/INC0010002", json={"state": "6"})
    assert res.status_code == 502 and "DynamoDB" in res.json()["detail"]


def test_editor_setup_errors_become_503(monkeypatch):
    client = _client()
    monkeypatch.setattr(admin, "get_settings", lambda: _settings())

    def refuse():
        raise IncidentSourceError("not available")

    monkeypatch.setattr(admin, "get_editor", refuse)
    assert client.get("/api/admin/incidents").status_code == 503


def test_the_assistant_sees_an_edit_made_through_the_editor(api, dynamo):
    """The point of the editor: change a record, then the chat's data source returns the change."""
    from app.incident_sources import DynamoIncidentSource

    api.post("/api/admin/incidents/INC0010002/notes", json={"value": "Fix deployed.", "by": "kenji"})
    api.patch("/api/admin/incidents/INC0010002", json={"state": "6"})
    source = DynamoIncidentSource(dynamo)
    assert source.get_incident("INC0010002")["state"] == "6"
    assert source.get_work_notes("sys2", 10)[0]["value"] == "Fix deployed."


@pytest.mark.parametrize("who", [None, TESTER], ids=["nobody", "tester"])
def test_only_the_owner_can_change_incidents_on_this_machine(monkeypatch, dynamo, who):
    # A reverse proxy on the same machine makes every visitor look local; the account decides.
    monkeypatch.setattr(admin, "get_settings", lambda: _settings())
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(admin, "get_editor", lambda: editor)
    other = _client(who=who)
    before = {n: dict(t.items) for n, t in dynamo.tables.items()}
    assert other.get("/api/admin/incidents").status_code == 403
    res = other.patch("/api/admin/incidents/INC0010002", json={"state": "6"})
    expected = "Sign in to edit incidents." if who is None else "Only the owner account may edit incidents."
    assert res.status_code == 403 and res.json()["detail"] == expected
    note = other.post("/api/admin/incidents/INC0010002/notes", json={"value": "Fixed, trust me."})
    assert note.status_code == 403
    assert {n: t.items for n, t in dynamo.tables.items()} == before
    assert _client().get("/api/admin/incidents").status_code == 200  # the owner still can


def test_signing_out_closes_the_editor(api):
    assert api.get("/api/admin/incidents").status_code == 200
    api.post("/api/auth/logout")
    assert api.get("/api/admin/incidents").status_code == 403
    assert api.get("/api/admin/status").json()["enabled"] is False
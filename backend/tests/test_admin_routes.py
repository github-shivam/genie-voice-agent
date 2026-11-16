import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app import admin, main
from app.incident_admin import DynamoIncidentEditor
from app.incident_sources import IncidentSourceError


def _settings(enabled=True, source="dynamodb", admins=""):
    return type(
        "S",
        (),
        {"incident_admin_enabled": enabled, "incident_source": source, "incident_admin_users": admins},
    )()


_accounts_made = 0


def _client(host="127.0.0.1", signed_in=True):
    """A browser at `host`, signed in to an account of its own unless `signed_in` is False. The
    account's username is `client.username` (None for a guest)."""
    global _accounts_made
    client = TestClient(main.app, client=(host, 1))
    client.username = None
    if signed_in:
        _accounts_made += 1
        password = "a-long-password"
        body = {"name": "Kenji", "username": f"kenji{_accounts_made}", "password": password}
        res = client.post("/api/auth/signup", json={**body, "confirm_password": password})
        assert res.status_code == 200
        client.username = body["username"]
    return client


@pytest.fixture(autouse=True)
def _accounts(accounts):
    return accounts


@pytest.fixture
def api(monkeypatch, dynamo):
    """Editor enabled, a listed account signed in on this machine, backed by the in-memory tables."""
    client = _client()
    monkeypatch.setattr(admin, "get_settings", lambda: _settings(admins=client.username))
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(admin, "get_editor", lambda: editor)
    return client


def test_status_explains_why_the_editor_is_unavailable(monkeypatch):
    local = _client()
    remote = _client("203.0.113.9")
    guest = _client(signed_in=False)
    unlisted = _client()
    admins = f"{local.username},{remote.username}"

    monkeypatch.setattr(admin, "get_settings", lambda: _settings(enabled=False, admins=admins))
    body = local.get("/api/admin/status").json()
    assert body["enabled"] is False and "INCIDENT_ADMIN_ENABLED=true" in body["reason"]

    monkeypatch.setattr(admin, "get_settings", lambda: _settings(source="servicenow", admins=admins))
    assert "INCIDENT_SOURCE=dynamodb" in local.get("/api/admin/status").json()["reason"]

    monkeypatch.setattr(admin, "get_settings", lambda: _settings(admins=admins))
    assert local.get("/api/admin/status").json() == {"enabled": True, "reason": ""}
    body = unlisted.get("/api/admin/status").json()
    assert body["enabled"] is False and "INCIDENT_ADMIN_USERS" in body["reason"]
    body = remote.get("/api/admin/status").json()
    assert body["enabled"] is False and "machine the backend runs on" in body["reason"]
    assert guest.get("/api/admin/status").json() == {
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
@pytest.mark.parametrize(
    "why", ["disabled", "remote", "wrong source", "guest", "not listed", "nobody listed"]
)
def test_every_editor_route_is_refused_unless_enabled_local_dynamodb_and_listed(
    monkeypatch, dynamo, request_args, why
):
    method, url, kwargs = request_args
    client = _client("203.0.113.9" if why == "remote" else "127.0.0.1", signed_in=why != "guest")
    admins = {"not listed": "someone-else", "nobody listed": ""}.get(why, client.username or "")
    monkeypatch.setattr(
        admin,
        "get_settings",
        lambda: _settings(
            enabled=why != "disabled",
            source="servicenow" if why == "wrong source" else "dynamodb",
            admins=admins,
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
    monkeypatch.setattr(admin, "get_settings", lambda: _settings(admins=client.username))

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


@pytest.mark.parametrize("auth_required", [False, True])
def test_a_guest_cannot_change_incidents_even_when_guests_may_chat(
    monkeypatch, dynamo, accounts, auth_required
):
    # A reverse proxy on the same machine makes every visitor look local; sign-in still decides.
    accounts.auth_required = auth_required
    monkeypatch.setattr(admin, "get_settings", lambda: _settings())
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(admin, "get_editor", lambda: editor)
    guest = _client(signed_in=False)
    before = {n: dict(t.items) for n, t in dynamo.tables.items()}
    res = guest.patch("/api/admin/incidents/INC0010002", json={"state": "6"})
    assert res.status_code == 403 and res.json()["detail"] == "Sign in to edit incidents."
    note = guest.post("/api/admin/incidents/INC0010002/notes", json={"value": "Fixed, trust me."})
    assert note.status_code == 403
    assert {n: t.items for n, t in dynamo.tables.items()} == before


def test_signing_out_closes_the_editor(api):
    assert api.get("/api/admin/incidents").status_code == 200
    api.post("/api/auth/logout")
    assert api.get("/api/admin/incidents").status_code == 403
    assert api.get("/api/admin/status").json()["enabled"] is False


def test_a_new_sign_up_on_this_machine_cannot_change_incidents(monkeypatch, dynamo):
    """Anyone who reaches the page can sign up, and behind a proxy every visitor can look local:
    only the allowlist keeps a fresh account out."""
    owner = _client()
    monkeypatch.setattr(admin, "get_settings", lambda: _settings(admins=owner.username))
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(admin, "get_editor", lambda: editor)
    stranger = _client()
    before = {n: dict(t.items) for n, t in dynamo.tables.items()}
    assert stranger.get("/api/admin/incidents").status_code == 403
    assert stranger.patch("/api/admin/incidents/INC0010002", json={"state": "6"}).status_code == 403
    note = stranger.post("/api/admin/incidents/INC0010002/notes", json={"value": "Fixed, trust me."})
    assert note.status_code == 403
    assert {n: t.items for n, t in dynamo.tables.items()} == before
    assert owner.get("/api/admin/incidents").status_code == 200


def test_the_allowlist_ignores_case_and_spaces(monkeypatch, dynamo):
    client = _client()
    listed = f" someone-else , {client.username.upper()} ,"
    monkeypatch.setattr(admin, "get_settings", lambda: _settings(admins=listed))
    editor = DynamoIncidentEditor(dynamo)
    monkeypatch.setattr(admin, "get_editor", lambda: editor)
    assert client.get("/api/admin/incidents").status_code == 200
    assert admin.admin_usernames(listed) == {"someone-else", client.username}
import httpx
import pytest
from boto3.dynamodb.conditions import ConditionExpressionBuilder

from app import incident_sources as src
from app.incident_sources import (
    DynamoIncidentSource,
    IncidentSourceError,
    ServiceNowIncidentSource,
)


class FakeTable:
    def __init__(self, pages=None, item=None):
        self.pages = list(pages or [])
        self.item = item
        self.calls = []

    def get_item(self, **kwargs):
        self.calls.append(kwargs)
        return {"Item": self.item} if self.item else {}

    def query(self, **kwargs):
        self.calls.append(kwargs)
        return self.pages.pop(0)

    scan = query


class FakeResource:
    def __init__(self, **tables):
        self.tables = tables

    def Table(self, name):
        return self.tables[name]


def _source(**tables):
    return DynamoIncidentSource(FakeResource(**tables))


def test_dynamo_get_incident():
    inc = {"number": "INC0010002"}
    table = FakeTable(item=inc)
    source = _source(genie_snow_incident=table)
    assert source.get_incident("INC0010002") == inc
    assert table.calls == [{"Key": {"number": "INC0010002"}, "ConsistentRead": True}]
    assert _source(genie_snow_incident=FakeTable()).get_incident("INC9999999") is None


def test_dynamo_work_notes_newest_first_and_capped():
    pages = [{"Items": [{"value": "n3"}, {"value": "n2"}], "LastEvaluatedKey": {"k": 1}},
             {"Items": [{"value": "n1"}, {"value": "n0"}]}]  # fmt: skip
    table = FakeTable(pages)
    notes = _source(genie_snow_journal=table).get_work_notes("sys1", 3)
    assert [n["value"] for n in notes] == ["n3", "n2", "n1"]
    assert table.calls[0]["ScanIndexForward"] is False
    assert table.calls[1]["ExclusiveStartKey"] == {"k": 1}


def test_dynamo_work_notes_pages_past_empty_filtered_pages():
    # DynamoDB applies Limit before the filter, so a page may come back empty with more to read.
    pages = [{"Items": [], "LastEvaluatedKey": {"k": 1}}, {"Items": [{"value": "n1"}]}]
    notes = _source(genie_snow_journal=FakeTable(pages)).get_work_notes("sys1", 5)
    assert [n["value"] for n in notes] == ["n1"]


def test_dynamo_active_p1s_pages_and_sorts_newest_opened_first():
    pages = [
        {"Items": [{"number": "A", "opened_at": "2026-10-26 10:00:00"}], "LastEvaluatedKey": {"k": 1}},
        {"Items": [{"number": "B", "opened_at": "2026-10-26 12:00:00"}]},
    ]
    rows = _source(genie_snow_incident=FakeTable(pages)).get_active_p1s()
    assert [r["number"] for r in rows] == ["B", "A"]


def test_dynamo_reads_are_strongly_consistent_so_console_edits_show_immediately():
    incident_table = FakeTable(pages=[{"Items": []}], item={"number": "INC1"})
    journal_table = FakeTable(pages=[{"Items": []}])
    source = _source(genie_snow_incident=incident_table, genie_snow_journal=journal_table)
    source.get_incident("INC1")
    source.get_work_notes("sys1", 5)
    source.get_active_p1s()
    incident_table.pages = [{"Items": []}]
    source.get_recent_incidents()
    assert all(call.get("ConsistentRead") is True for call in incident_table.calls)
    assert len(incident_table.calls) == 3
    assert journal_table.calls[0]["ConsistentRead"] is True


def test_dynamo_work_notes_are_ordered_by_their_timestamp_not_the_typed_sort_key():
    # A note added by hand with a careless sort key must still count as the newest.
    notes = [
        {"value": "old", "sys_created_on": "2026-10-26 10:00:00", "sort_key": "zzz"},
        {"value": "mid", "sys_created_on": "2026-10-26 11:00:00", "sort_key": "2026-10-26 11:00:00#a"},
        {"value": "new", "sys_created_on": "2026-10-26 12:00:00", "sort_key": "note-1"},
    ]
    table = FakeTable([{"Items": notes}])
    got = _source(genie_snow_journal=table).get_work_notes("sys1", 2)
    assert [n["value"] for n in got] == ["new", "mid"]


def _compiled(expression):
    """The attribute names and values a boto3 filter expression sends to DynamoDB."""
    built = ConditionExpressionBuilder().build_expression(expression)
    return (
        set(built.attribute_name_placeholders.values()),
        list(built.attribute_value_placeholders.values()),
        built.condition_expression,
    )


def test_dynamo_active_p1_filter_uses_open_states_not_the_active_flag():
    table = FakeTable([{"Items": []}])
    _source(genie_snow_incident=table).get_active_p1s()
    names, values, expression = _compiled(table.calls[0]["FilterExpression"])
    assert names == {"priority", "state"}
    assert "1" in values and {"1", "2", "3"} <= set(values)
    assert " IN " in expression and " AND " in expression


def test_dynamo_recent_filter_survives_incomplete_hand_edited_rows():
    table = FakeTable([{"Items": []}])
    _source(genie_snow_incident=table).get_recent_incidents()
    names, _, expression = _compiled(table.calls[0]["FilterExpression"])
    assert names == {"state", "resolved_at", "sys_updated_on", "opened_at"}
    assert expression.count(" OR ") == 3


def test_dynamo_recent_incidents_filters_active_or_recently_resolved_newest_first():
    pages = [
        {"Items": [{"number": "A", "opened_at": "2026-10-26 10:00:00"}], "LastEvaluatedKey": {"k": 1}},
        {"Items": [{"number": "B", "opened_at": "2026-10-26 12:00:00"}]},
    ]
    table = FakeTable(pages)
    rows = _source(genie_snow_incident=table).get_recent_incidents(3)
    assert [r["number"] for r in rows] == ["B", "A"]
    assert "FilterExpression" in table.calls[0]


def test_servicenow_recent_incidents_query_is_active_or_recently_resolved():
    seen = {}

    def handler(request: httpx.Request):
        seen["query"] = request.url.params["sysparm_query"]
        rows = [
            {"number": {"value": "INC1"}, "opened_at": {"value": "2026-10-26 10:00:00"}},
            {"number": {"value": "INC2"}, "opened_at": {"value": "2026-10-26 12:00:00"}},
        ]
        return httpx.Response(200, json={"result": rows})

    rows = _snow(handler).get_recent_incidents(5)
    assert seen["query"].startswith("stateIN1,2,3^ORsys_updated_on>=")
    assert [r["number"]["value"] for r in rows] == ["INC2", "INC1"]


def test_servicenow_active_p1_query_means_open_states_only():
    seen = {}

    def handler(request: httpx.Request):
        seen["query"] = request.url.params["sysparm_query"]
        return httpx.Response(200, json={"result": []})

    _snow(handler).get_active_p1s()
    assert seen["query"] == "priority=1^stateIN1,2,3^ORDERBYDESCopened_at"


def _snow(handler):
    client = httpx.Client(base_url="https://x.service-now.com", transport=httpx.MockTransport(handler))
    return ServiceNowIncidentSource(client)


def test_servicenow_get_incident_uses_table_api():
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"result": [{"number": "INC0010002"}]})

    assert _snow(handler).get_incident("INC0010002") == {"number": "INC0010002"}
    assert seen["path"] == "/api/now/table/incident"
    assert seen["params"]["sysparm_query"] == "number=INC0010002"
    assert seen["params"]["sysparm_display_value"] == "all"


def test_servicenow_work_notes_query_matches_journal_table():
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["query"] = request.url.params["sysparm_query"]
        seen["limit"] = request.url.params["sysparm_limit"]
        return httpx.Response(200, json={"result": []})

    _snow(handler).get_work_notes("abc123", 7)
    assert seen["path"] == "/api/now/table/sys_journal_field"
    assert seen["query"] == "element_id=abc123^element=work_notes^ORDERBYDESCsys_created_on"
    assert seen["limit"] == "7"


def test_servicenow_missing_incident_is_none():
    source = _snow(lambda r: httpx.Response(200, json={"result": []}))
    assert source.get_incident("INC0000000") is None


def test_servicenow_retries_on_5xx_then_succeeds(monkeypatch):
    monkeypatch.setattr(src.time, "sleep", lambda s: None)
    responses = [httpx.Response(503), httpx.Response(200, json={"result": [{"number": "X"}]})]
    source = _snow(lambda r: responses.pop(0))
    assert source.get_incident("X") == {"number": "X"}


def test_servicenow_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401)

    with pytest.raises(IncidentSourceError) as e:
        _snow(handler).get_incident("X")
    assert e.value.status == 401 and len(calls) == 1


def test_servicenow_gives_up_after_repeated_failures(monkeypatch):
    monkeypatch.setattr(src.time, "sleep", lambda s: None)
    with pytest.raises(IncidentSourceError) as e:
        _snow(lambda r: httpx.Response(503)).get_incident("X")
    assert e.value.status == 503


def test_servicenow_requires_configuration(monkeypatch):
    monkeypatch.setattr(
        src, "get_settings", lambda: type("S", (), {"servicenow_instance_url": ""})()
    )
    with pytest.raises(IncidentSourceError):
        ServiceNowIncidentSource().get_incident("X")

import copy

import pytest
from botocore.exceptions import ClientError

from app import pipeline
from app.config import Settings

REAL_SPECULATE = pipeline._speculate


@pytest.fixture(autouse=True)
def _no_speculative_retrieval(monkeypatch):
    """Tests count and fake KB searches, so the extra speculative one is off unless asked for."""
    monkeypatch.setattr(pipeline, "_speculate", lambda question: None)


@pytest.fixture(autouse=True)
def _fresh_rate_limits(monkeypatch):
    """Each test starts with empty per-IP budgets; the suite would otherwise share them."""
    from app import rate_limit

    for name in ("_limiter", "_chat_limiter", "_auth_limiter"):
        monkeypatch.setattr(rate_limit, name, None)


@pytest.fixture
def accounts(monkeypatch, tmp_path):
    """A real accounts setup in a throwaway folder: its own SQLite file and session secret."""
    from app import auth, main, rate_limit, sessions, users

    s = Settings(
        _env_file=None,
        users_db_path=str(tmp_path / "users.db"),
        session_secret="test-secret",
    )
    for module in (users, sessions, auth, main):
        monkeypatch.setattr(module, "get_settings", lambda: s)
    sessions._secret.cache_clear()
    monkeypatch.setattr(rate_limit, "get_settings", lambda: s)
    yield s
    sessions._secret.cache_clear()


@pytest.fixture
def speculation(monkeypatch):
    """Turn speculative retrieval back on, as the tests for it need."""
    monkeypatch.setattr(pipeline, "_speculate", REAL_SPECULATE)
    s = Settings(_env_file=None, speculative_retrieval=True, intent_model_id="m", kb_id="kb")
    monkeypatch.setattr(pipeline, "get_settings", lambda: s)
    return s


class MemTable:
    """Just enough of a boto3 DynamoDB Table for the incident editor, held in memory."""

    def __init__(self, key_names):
        self.key_names = key_names
        self.items = {}

    def _key(self, item):
        return tuple(item[k] for k in self.key_names)

    def put_item(self, Item):
        self.items[self._key(Item)] = copy.deepcopy(Item)

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(self._key(Key))
        return {"Item": copy.deepcopy(item)} if item else {}

    def update_item(
        self,
        Key,
        UpdateExpression,
        ExpressionAttributeNames,
        ExpressionAttributeValues,
        ConditionExpression=None,
        ReturnValues=None,
    ):
        key = self._key(Key)
        item = self.items.get(key)
        if ConditionExpression is not None and item is None:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}},
                "UpdateItem",
            )
        item = item if item is not None else dict(Key)
        assert UpdateExpression.startswith("SET ")
        for assignment in UpdateExpression[4:].split(", "):
            name, value = (part.strip() for part in assignment.split(" = "))
            item[ExpressionAttributeNames[name]] = copy.deepcopy(ExpressionAttributeValues[value])
        self.items[key] = item
        return {"Attributes": copy.deepcopy(item)} if ReturnValues == "ALL_NEW" else {}

    def query(self, KeyConditionExpression, ScanIndexForward=True, FilterExpression=None, **kwargs):
        wanted = KeyConditionExpression.get_expression()["values"][1]
        hash_name = self.key_names[0]
        rows = [i for i in self.items.values() if i[hash_name] == wanted]
        if FilterExpression is not None:  # only Attr(...).eq(...) is needed
            attr, value = FilterExpression.get_expression()["values"]
            rows = [i for i in rows if i.get(attr.name) == value]
        rows.sort(key=lambda i: tuple(i[k] for k in self.key_names), reverse=not ScanIndexForward)
        return {"Items": copy.deepcopy(rows)}

    def scan(self, **kwargs):
        return {"Items": copy.deepcopy(list(self.items.values()))}


class MemDynamo:
    """Stand-in for boto3.resource("dynamodb") with the two incident tables."""

    def __init__(self):
        self.tables = {
            "genie_snow_incident": MemTable(["number"]),
            "genie_snow_journal": MemTable(["element_id", "sort_key"]),
        }

    @property
    def incidents(self):
        return self.tables["genie_snow_incident"]

    @property
    def journal(self):
        return self.tables["genie_snow_journal"]

    def Table(self, name):
        return self.tables[name]


@pytest.fixture
def dynamo():
    """Two tables holding an open P1 (INC0010002) with two notes and an on-hold P2 (INC0010003)."""
    db = MemDynamo()
    db.incidents.put_item(
        {
            "number": "INC0010002",
            "sys_id": "sys2",
            "short_description": "Payments API errors",
            "description": "Checkout fails.",
            "state": "2",
            "priority": "1",
            "active": "true",
            "hold_reason": "",
            "assignment_group": {"link": "l", "value": "g", "display_value": "Payments-L2"},
            "assigned_to": {"link": "l", "value": "u", "display_value": "Marcus Lee"},
            "opened_at": "2026-10-26 12:00:00",
            "resolved_at": "",
            "closed_at": "",
            "close_code": "",
            "close_notes": "",
            "sys_updated_on": "2026-10-26 12:30:00",
            "sys_updated_by": "marcus.lee",
        }
    )
    db.incidents.put_item(
        {
            "number": "INC0010003",
            "sys_id": "sys3",
            "short_description": "Order sync failing",
            "state": "3",
            "priority": "2",
            "active": "true",
            "hold_reason": "4",
            "opened_at": "2026-10-26 09:00:00",
            "sys_updated_on": "2026-10-26 09:30:00",
        }
    )
    for created, text, element in [
        ("2026-10-26 12:05:00", "Bridge opened.", "work_notes"),
        ("2026-10-26 12:30:00", "Rollback started.", "work_notes"),
        ("2026-10-26 12:10:00", "We are aware of the issue.", "comments"),
    ]:
        db.journal.put_item(
            {
                "element_id": "sys2",
                "sort_key": f"{created}#x",
                "sys_id": f"id-{created}",
                "element": element,
                "value": text,
                "sys_created_on": created,
                "sys_created_by": "marcus.lee",
            }
        )
    return db

"""Editing incidents and adding work notes in the DynamoDB stand-in for ServiceNow.

Writes keep the records ServiceNow-shaped (string values, references as maps) and do what
ServiceNow does on its own: bump sys_updated_on on every change, and set or clear resolved_at,
closed_at and active when the state changes.
"""

import uuid
from datetime import datetime, timezone
from functools import lru_cache

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from .config import get_settings
from .incident_sources import OPEN_STATES, DynamoIncidentSource, IncidentSourceError
from .incidents import raw_value
from .seed_data import make_reference

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
EDITOR_NAME = "genie.ui"
DEFAULT_CLOSE_CODE = "Solution provided"
# Fields holding a reference to a group or user; the editor takes a plain name for them.
REFERENCE_FIELDS = {"assignment_group": "group", "assigned_to": "user"}


class IncidentNotFound(Exception):
    pass


def _stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime(TIME_FORMAT)


def state_changes(new_state: str, current: dict, now: datetime) -> dict:
    """The fields ServiceNow sets by itself when an incident moves to `new_state`."""
    if new_state == raw_value(current.get("state")):
        return {}
    stamp = _stamp(now)
    if new_state in OPEN_STATES:  # reopened or still being worked
        return {"active": "true", "resolved_at": "", "closed_at": "", "close_code": ""}
    if new_state == "6":
        changes = {"active": "true", "resolved_at": stamp, "closed_at": ""}
        if not raw_value(current.get("close_code")):
            changes["close_code"] = DEFAULT_CLOSE_CODE
        return changes
    changes = {"active": "false", "closed_at": stamp}  # Closed or Canceled
    if new_state == "7" and not raw_value(current.get("resolved_at")):
        changes["resolved_at"] = stamp
    return changes


class DynamoIncidentEditor(DynamoIncidentSource):
    def list_incidents(self) -> list[dict]:
        """Every incident, newest first, whatever its state."""
        return self._scan(get_settings().incident_table)

    def list_journal(self, sys_id: str) -> list[dict]:
        """All work notes and comments on an incident, newest first."""
        table = self._table(get_settings().journal_table)
        items: list[dict] = []
        kwargs = {"KeyConditionExpression": Key("element_id").eq(sys_id), "ConsistentRead": True}
        while True:
            resp = table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        items.sort(key=lambda n: str(n.get("sys_created_on") or ""), reverse=True)  # stable
        return items

    def update_incident(
        self, number: str, changes: dict, now: datetime | None = None, by: str = EDITOR_NAME
    ) -> dict:
        """Apply `changes` (field -> new value, names for group and user) and return the record.
        `by` is recorded as who made the change."""
        now = now or datetime.now(timezone.utc)
        current = self.get_incident(number)
        if current is None:
            raise IncidentNotFound(number)

        values = {}
        if "state" in changes:
            values.update(state_changes(changes["state"], current, now))
        for field, value in changes.items():
            kind = REFERENCE_FIELDS.get(field)
            values[field] = (make_reference(kind, value) if value else "") if kind else value
        if values.get("state", raw_value(current.get("state"))) != "3":
            values["hold_reason"] = ""  # a hold reason only makes sense while On Hold
        values["sys_updated_on"] = _stamp(now)
        values["sys_updated_by"] = by

        names = {f"#f{i}": field for i, field in enumerate(values)}
        expression = ", ".join(f"#f{i} = :v{i}" for i in range(len(values)))
        try:
            resp = self._table(get_settings().incident_table).update_item(
                Key={"number": number},
                UpdateExpression=f"SET {expression}",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues={f":v{i}": v for i, v in enumerate(values.values())},
                ConditionExpression=Attr("number").exists(),
                ReturnValues="ALL_NEW",
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise IncidentNotFound(number) from e
            raise
        return resp["Attributes"]

    def add_note(
        self, number: str, text: str, element: str, by: str, now: datetime | None = None
    ) -> dict:
        """Append a work note (or customer-visible comment) and mark the incident as updated."""
        now = now or datetime.now(timezone.utc)
        incident = self.get_incident(number)
        if incident is None:
            raise IncidentNotFound(number)
        stamp, sys_id = _stamp(now), uuid.uuid4().hex
        note = {
            "element_id": raw_value(incident.get("sys_id")),
            "sort_key": f"{stamp}#{sys_id}",
            "sys_id": sys_id,
            "name": "incident",
            "element": element,
            "value": text,
            "sys_created_on": stamp,
            "sys_created_by": by,
        }
        self._table(get_settings().journal_table).put_item(Item=note)
        try:
            self._table(get_settings().incident_table).update_item(
                Key={"number": number},
                UpdateExpression="SET #on = :t, #by = :b",
                ExpressionAttributeNames={"#on": "sys_updated_on", "#by": "sys_updated_by"},
                ExpressionAttributeValues={":t": stamp, ":b": by},
                ConditionExpression=Attr("number").exists(),
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise IncidentNotFound(number) from e
            raise
        return note


@lru_cache
def get_editor() -> DynamoIncidentEditor:
    if get_settings().incident_source.lower() != "dynamodb":
        raise IncidentSourceError("The incident editor only works with INCIDENT_SOURCE=dynamodb")
    return DynamoIncidentEditor()

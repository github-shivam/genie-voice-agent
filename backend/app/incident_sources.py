"""Where incident data comes from.

Both sources return records shaped like ServiceNow's Table API rows (string values,
reference fields as maps), so `incidents.py` does not care which one is in use. The
DynamoDB source stands in for ServiceNow until real access exists; nothing is cached,
so edits made in the DynamoDB console show up on the next question.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Protocol

import boto3
import httpx
from boto3.dynamodb.conditions import Attr, Key

from .config import get_settings
from .incidents import raw_value

log = logging.getLogger("voice_ai_genie")

TIMEOUT = httpx.Timeout(20.0, connect=10.0)
MAX_ATTEMPTS = 3
# How long after resolution an incident can still be asked about by name.
RECENT_DAYS = 7
# New, In Progress, On Hold: the incident still needs work.
OPEN_STATES = ("1", "2", "3")


class IncidentSourceError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class IncidentSource(Protocol):
    def get_incident(self, number: str) -> dict | None: ...

    def get_work_notes(self, sys_id: str, limit: int) -> list[dict]:
        """Work notes for one incident, newest first."""
        ...

    def get_active_p1s(self) -> list[dict]: ...

    def get_recent_incidents(self, days: int = RECENT_DAYS) -> list[dict]:
        """Open incidents plus ones resolved or updated within `days`, for finding one by name."""
        ...


def _cutoff(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


class DynamoIncidentSource:
    def __init__(self, resource=None):
        self._resource = resource

    def _table(self, name: str):
        if self._resource is None:
            self._resource = boto3.resource("dynamodb", region_name=get_settings().aws_region)
        return self._resource.Table(name)

    # Every read is strongly consistent, so an edit made in the console is seen by the very
    # next question instead of possibly a moment later.

    def _scan(self, table_name: str, filter_expression=None) -> list[dict]:
        table = self._table(table_name)
        items: list[dict] = []
        kwargs = {"ConsistentRead": True}
        if filter_expression is not None:
            kwargs["FilterExpression"] = filter_expression
        while True:
            resp = table.scan(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return sorted(items, key=lambda i: str(i.get("opened_at", "")), reverse=True)

    def get_incident(self, number: str) -> dict | None:
        table = self._table(get_settings().incident_table)
        return table.get_item(Key={"number": number}, ConsistentRead=True).get("Item")

    def get_work_notes(self, sys_id: str, limit: int) -> list[dict]:
        table = self._table(get_settings().journal_table)
        notes: list[dict] = []
        kwargs = {
            "KeyConditionExpression": Key("element_id").eq(sys_id),
            "FilterExpression": Attr("element").eq("work_notes"),
            "ScanIndexForward": False,
            "ConsistentRead": True,
        }
        # An incident has few notes, so read them all (DynamoDB applies Limit before the
        # filter anyway) and order by the note's own timestamp. The sort key is typed by hand
        # when adding a note in the console, so it is not trusted to put the newest first.
        while True:
            resp = table.query(**kwargs)
            notes.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        notes.sort(key=lambda n: str(n.get("sys_created_on") or ""), reverse=True)  # stable
        return notes[:limit]

    def get_active_p1s(self) -> list[dict]:
        # Open means New, In Progress or On Hold. Resolved is not open even if `active` still
        # says "true", which is how ServiceNow leaves an incident that is resolved but not closed.
        return self._scan(
            get_settings().incident_table,
            Attr("priority").eq("1") & Attr("state").is_in(list(OPEN_STATES)),
        )

    def get_recent_incidents(self, days: int = RECENT_DAYS) -> list[dict]:
        # Hand-edited rows may not have every timestamp set, so any of them can keep an
        # incident in view.
        cutoff = _cutoff(days)
        return self._scan(
            get_settings().incident_table,
            Attr("state").is_in(list(OPEN_STATES))
            | Attr("resolved_at").gte(cutoff)
            | Attr("sys_updated_on").gte(cutoff)
            | Attr("opened_at").gte(cutoff),
        )


class ServiceNowIncidentSource:
    """The real ServiceNow Table API. Untested against a live instance so far."""

    def __init__(self, client: httpx.Client | None = None):
        self._client = client

    def _http(self) -> httpx.Client:
        if self._client is None:
            s = get_settings()
            if not (s.servicenow_instance_url and s.servicenow_user and s.servicenow_password):
                raise IncidentSourceError("ServiceNow is not configured")
            self._client = httpx.Client(
                base_url=s.servicenow_instance_url.rstrip("/"),
                auth=(s.servicenow_user, s.servicenow_password),
                headers={"Accept": "application/json"},
                timeout=TIMEOUT,
            )
        return self._client

    def _rows(self, table: str, query: str, limit: int) -> list[dict]:
        params = {
            "sysparm_query": query,
            "sysparm_limit": str(limit),
            "sysparm_display_value": "all",
        }
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self._http().get(f"/api/now/table/{table}", params=params)
            except httpx.HTTPError as e:
                if attempt == MAX_ATTEMPTS:
                    raise IncidentSourceError(f"ServiceNow request failed: {e}") from e
            else:
                if resp.status_code == 200:
                    return resp.json().get("result", [])
                retryable = resp.status_code == 429 or resp.status_code >= 500
                if not retryable or attempt == MAX_ATTEMPTS:
                    raise IncidentSourceError(
                        f"ServiceNow returned {resp.status_code}", resp.status_code
                    )
            time.sleep(0.5 * attempt)
        raise AssertionError("unreachable")

    def get_incident(self, number: str) -> dict | None:
        rows = self._rows("incident", f"number={number}", 1)
        return rows[0] if rows else None

    def get_work_notes(self, sys_id: str, limit: int) -> list[dict]:
        query = f"element_id={sys_id}^element=work_notes^ORDERBYDESCsys_created_on"
        return self._rows("sys_journal_field", query, limit)

    def get_active_p1s(self) -> list[dict]:
        query = f"priority=1^stateIN{','.join(OPEN_STATES)}^ORDERBYDESCopened_at"
        return self._rows("incident", query, 20)

    def get_recent_incidents(self, days: int = RECENT_DAYS) -> list[dict]:
        # Open incidents, or any touched (including resolved) since the cutoff.
        query = f"stateIN{','.join(OPEN_STATES)}^ORsys_updated_on>={_cutoff(days)}"
        rows = self._rows("incident", query, 200)
        return sorted(rows, key=lambda r: str(raw_value(r.get("opened_at"))), reverse=True)


@lru_cache
def get_source() -> IncidentSource:
    kind = get_settings().incident_source.lower()
    if kind == "dynamodb":
        return DynamoIncidentSource()
    if kind == "servicenow":
        return ServiceNowIncidentSource()
    raise IncidentSourceError(f"Unknown INCIDENT_SOURCE '{kind}'")

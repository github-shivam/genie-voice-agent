"""Sample incidents for the DynamoDB stand-in for ServiceNow.

The files in backend/seed use two shorthands that are expanded when loaded, so the items
stored in DynamoDB have the same shape as ServiceNow Table API rows:
  "@-90m"            -> a UTC timestamp 90 minutes before now ("2026-10-26 14:03:11")
  "@group:Payments-L2" -> {"link", "value", "display_value"} reference to that record
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
LINK_BASE = "https://example.service-now.com/api/now/table"
REF_TABLES = {
    "group": "sys_user_group",
    "user": "sys_user",
    "service": "cmdb_ci_service",
    "ci": "cmdb_ci",
    "change": "change_request",
}
_TIME_RE = re.compile(r"^@-(\d+)([mhd])$")
_REF_RE = re.compile(r"^@(" + "|".join(REF_TABLES) + r"):(.+)$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def make_reference(kind: str, name: str) -> dict:
    """A reference field as the ServiceNow Table API returns it (sysparm_display_value=all).

    The sys_id is derived from the name, so the same group or user always gets the same id.
    """
    sys_id = hashlib.md5(f"{kind}:{name}".encode()).hexdigest()
    return {
        "link": f"{LINK_BASE}/{REF_TABLES[kind]}/{sys_id}",
        "value": sys_id,
        "display_value": name,
    }


def _expand(value, now: datetime):
    if not isinstance(value, str):
        return value
    if m := _TIME_RE.match(value):
        then = now - timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})
        return then.strftime("%Y-%m-%d %H:%M:%S")
    if m := _REF_RE.match(value):
        return make_reference(*m.groups())
    return value


def load_seed(now: datetime | None = None) -> tuple[list[dict], list[dict]]:
    """Return (incident items, journal items) ready to put into DynamoDB."""
    now = now or datetime.now(timezone.utc)
    raw_incidents = json.loads((SEED_DIR / "incidents.json").read_text(encoding="utf-8"))
    raw_journal = json.loads((SEED_DIR / "journal.json").read_text(encoding="utf-8"))

    incidents = [{k: _expand(v, now) for k, v in rec.items()} for rec in raw_incidents]
    sys_ids = {i["number"]: i["sys_id"] for i in incidents}

    journal = []
    for row in raw_journal:
        element_id = sys_ids[row["incident"]]
        created_on = _expand(row["sys_created_on"], now)
        sys_id = hashlib.md5(f"{element_id}|{created_on}|{row['value']}".encode()).hexdigest()
        journal.append(
            {
                "element_id": element_id,
                "sort_key": f"{created_on}#{sys_id}",
                "sys_id": sys_id,
                "name": "incident",
                "element": row.get("element", "work_notes"),
                "value": row["value"],
                "sys_created_on": created_on,
                "sys_created_by": row["sys_created_by"],
            }
        )
    return incidents, journal

"""Create the DynamoDB tables for the ServiceNow stand-in (if missing) and load sample incidents.

Run from the backend folder:
    python -m scripts.seed_incidents            # load samples; skips if they already exist
    python -m scripts.seed_incidents --reset    # delete the sample incidents and notes, then reload

It also creates the table for changes the agent proposed and the person has not confirmed yet
(AGENT_ACTIONS_TABLE, partition key 'user_id', with TTL on 'expires_at'), and the one for each
account's last grounded answer (ANSWER_MEMORY_TABLE, the same keys), which both start empty.

Only the sample incidents (INC0010001 to INC0010005) are ever touched; other items in the
tables are left alone. Needs dynamodb:CreateTable, DescribeTable, DescribeTimeToLive,
UpdateTimeToLive, PutItem, GetItem, Query and DeleteItem. The app itself needs GetItem, Query and
Scan on the incident tables; with AGENT_ACTIONS_ENABLED also UpdateItem and PutItem on them, and
GetItem, PutItem and DeleteItem on the actions table.
"""

import argparse
import sys

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from app.config import get_settings
from app.seed_data import load_seed


def _table_exists(client, name: str) -> bool:
    try:
        client.describe_table(TableName=name)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return False
        raise


def ensure_table(dynamodb, name: str, key_schema: list[tuple[str, str]]) -> None:
    if _table_exists(dynamodb.meta.client, name):
        print(f"Table {name}: exists")
        return
    table = dynamodb.create_table(
        TableName=name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n, _ in key_schema],
        KeySchema=[{"AttributeName": n, "KeyType": kind} for n, kind in key_schema],
    )
    table.wait_until_exists()
    print(f"Table {name}: created")


def ensure_ttl(dynamodb, name: str, attribute: str) -> None:
    """Let DynamoDB delete items once `attribute` (Unix seconds) has passed."""
    client = dynamodb.meta.client
    status = client.describe_time_to_live(TableName=name)["TimeToLiveDescription"]
    if status.get("TimeToLiveStatus") in ("ENABLED", "ENABLING"):
        return
    client.update_time_to_live(
        TableName=name, TimeToLiveSpecification={"Enabled": True, "AttributeName": attribute}
    )
    print(f"Table {name}: TTL on {attribute}")


def delete_seed(incident_table, journal_table, incidents: list[dict]) -> None:
    for inc in incidents:
        resp = journal_table.query(KeyConditionExpression=Key("element_id").eq(inc["sys_id"]))
        for item in resp.get("Items", []):
            journal_table.delete_item(
                Key={"element_id": item["element_id"], "sort_key": item["sort_key"]}
            )
        incident_table.delete_item(Key={"number": inc["number"]})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--reset", action="store_true", help="delete and reload the samples")
    args = parser.parse_args()

    s = get_settings()
    dynamodb = boto3.resource("dynamodb", region_name=s.aws_region)
    incidents, journal = load_seed()

    try:
        ensure_table(dynamodb, s.incident_table, [("number", "HASH")])
        ensure_table(dynamodb, s.journal_table, [("element_id", "HASH"), ("sort_key", "RANGE")])
        ensure_table(dynamodb, s.agent_actions_table, [("user_id", "HASH")])
        ensure_ttl(dynamodb, s.agent_actions_table, "expires_at")
        ensure_table(dynamodb, s.answer_memory_table, [("user_id", "HASH")])
        ensure_ttl(dynamodb, s.answer_memory_table, "expires_at")
        incident_table = dynamodb.Table(s.incident_table)
        journal_table = dynamodb.Table(s.journal_table)

        if args.reset:
            delete_seed(incident_table, journal_table, incidents)
        elif any("Item" in incident_table.get_item(Key={"number": i["number"]}) for i in incidents):
            print("Sample incidents already exist; use --reset to reload them.")
            return 0

        with incident_table.batch_writer() as batch:
            for item in incidents:
                batch.put_item(Item=item)
        with journal_table.batch_writer() as batch:
            for item in journal:
                batch.put_item(Item=item)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        print(f"AWS error ({code}): {e.response['Error']['Message']}", file=sys.stderr)
        if code in ("AccessDeniedException", "UnrecognizedClientException"):
            print(
                "The AWS identity needs dynamodb:CreateTable, DescribeTable, DescribeTimeToLive, "
                "UpdateTimeToLive, PutItem, GetItem, Query and DeleteItem. Alternatively create "
                f"the tables by hand in the console ({s.incident_table}: partition key 'number' "
                f"String; {s.journal_table}: partition key 'element_id' String, sort key "
                f"'sort_key' String; {s.agent_actions_table}: partition key 'user_id' String, "
                "TTL attribute 'expires_at') and re-run.",
                file=sys.stderr,
            )
        return 1

    print(f"Loaded {len(incidents)} incidents and {len(journal)} journal entries in {s.aws_region}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

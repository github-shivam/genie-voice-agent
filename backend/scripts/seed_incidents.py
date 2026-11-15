"""Create the DynamoDB tables for the ServiceNow stand-in (if missing) and load sample incidents.

Run from the backend folder:
    python -m scripts.seed_incidents            # load samples; skips if they already exist
    python -m scripts.seed_incidents --reset    # delete the sample incidents and notes, then reload

Only the sample incidents (INC0010001 to INC0010005) are ever touched; other items in the
tables are left alone. Needs dynamodb:CreateTable, DescribeTable, PutItem, GetItem, Query
and DeleteItem. The app itself only needs GetItem, Query and Scan.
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
                "The AWS identity needs dynamodb:CreateTable, DescribeTable, PutItem, GetItem, "
                "Query and DeleteItem. Alternatively create the tables by hand in the console "
                f"({s.incident_table}: partition key 'number' String; {s.journal_table}: "
                "partition key 'element_id' String, sort key 'sort_key' String) and re-run.",
                file=sys.stderr,
            )
        return 1

    print(f"Loaded {len(incidents)} incidents and {len(journal)} journal entries in {s.aws_region}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

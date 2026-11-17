"""Build the verified topic catalog from the knowledge base (see app/topic_catalog.py).

Run from the backend folder after every knowledge-base sync:
    python -m scripts.build_topic_catalog --dry-run     # list documents and estimate the calls
    python -m scripts.build_topic_catalog               # build, verify and publish
    python -m scripts.build_topic_catalog --max-calls 150

1. List the documents in the knowledge base's data source, and read the last finished sync.
2. For each document, read it from the data source's S3 bucket and have a model propose topics
   from it (a Converse document block), each with a short label and a natural question, by a
   forced tool call.
3. Embed each candidate's question (Titan) and drop near-duplicates: a candidate whose question is
   more similar than TOPIC_CATALOG_DEDUP_SIMILARITY to one already kept.
4. Ask each remaining question through the real answer pipeline (pipeline.search_kb, then
   pipeline.answer_from_passages): the same retrieval, relevance floor, answer model and found
   gate a person's question goes through. Only candidates it answers are kept.
5. Write them to TOPIC_CATALOG_TABLE (created if missing) as a new version, recording the sync they
   were verified against, and switch to it.

Bedrock calls (retrievals, model and embedding calls) are counted and held to --max-calls: once the
budget is spent, the candidates not yet verified are left out, taken evenly across documents. Listing
documents and syncs is not counted. Nothing from .env is printed.
"""

import argparse
import hashlib
import sys
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

from app import kb, llm, pipeline, topic_catalog
from app.config import get_settings
from app.prompts import PROPOSE_TOPICS_TOOL, TOPIC_PROPOSER_PROMPT
from app.spoken_line import check_spoken_line
from app.topic_catalog import CatalogMeta, DynamoTopicCatalog, Topic

MAX_QUESTION_CHARS = 200
# The file types a Converse document block takes, by extension, and its size limit.
DOCUMENT_FORMATS = {
    "pdf": "pdf", "csv": "csv", "doc": "doc", "docx": "docx", "xls": "xls", "xlsx": "xlsx",
    "html": "html", "htm": "html", "txt": "txt", "md": "md",
}
MAX_DOCUMENT_BYTES = 4_500_000


class Budget:
    """Counts the Bedrock calls made by the clients it watches."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def watch(self, client) -> None:
        client.meta.events.register("before-call", self._count)

    def _count(self, **_) -> None:
        self.used += 1

    def left(self) -> int:
        return self.limit - self.used


def _documents(kb_id: str, source_id: str) -> list[str]:
    """The S3 URIs of the documents the knowledge base has indexed."""
    client = topic_catalog._agent_client()
    uris, token = [], None
    while True:
        args = {"knowledgeBaseId": kb_id, "dataSourceId": source_id, "maxResults": 100}
        if token:
            args["nextToken"] = token
        page = client.list_knowledge_base_documents(**args)
        for d in page.get("documentDetails", []):
            uri = (d.get("identifier") or {}).get("s3", {}).get("uri", "")
            if uri and d.get("status") == "INDEXED":
                uris.append(uri)
        token = page.get("nextToken")
        if not token:
            return sorted(uris)


def _document_block(uri: str) -> dict | None:
    """The document as a Converse document block, read from the data source's S3 bucket; None for
    a file type Converse does not read or one that is too large."""
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    name = key.rsplit("/", 1)[-1]
    fmt = DOCUMENT_FORMATS.get(name.rsplit(".", 1)[-1].lower())
    if fmt is None:
        return None
    s3 = boto3.client("s3", region_name=get_settings().aws_region)
    if s3.head_object(Bucket=bucket, Key=key)["ContentLength"] > MAX_DOCUMENT_BYTES:
        return None
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    # Converse allows only letters, digits, spaces, hyphens, parentheses and brackets in the name.
    title = "".join(c if c.isalnum() else " " for c in name.rsplit(".", 1)[0])
    return {"document": {"format": fmt, "name": " ".join(title.split())[:200] or "document", "source": {"bytes": body}}}


def _propose(document: dict, count: int, label_words: int) -> list[dict]:
    """Candidate topics from one document: a forced tool call, labels checked like any spoken line."""
    s = get_settings()
    resp = llm._client().converse(
        modelId=s.topic_catalog_model_id or s.bedrock_model_id,
        system=[{"text": TOPIC_PROPOSER_PROMPT.format(count=count, label_words=label_words)}],
        messages=[{"role": "user", "content": [document, {"text": "Propose topics from this document."}]}],
        toolConfig={"tools": [PROPOSE_TOPICS_TOOL], "toolChoice": {"tool": {"name": "propose_topics"}}},
        inferenceConfig={"maxTokens": 1500},
    )
    topics = []
    for block in resp["output"]["message"]["content"]:
        data = (block.get("toolUse") or {}).get("input") or {}
        for t in data.get("topics", []) if isinstance(data, dict) else []:
            if not isinstance(t, dict):
                continue
            label = check_spoken_line(str(t.get("label") or ""), max_words=label_words)
            question = " ".join(str(t.get("question") or "").split())[:MAX_QUESTION_CHARS]
            if label and question:
                topics.append({"label": label, "question": question})
    return topics[:count]


def _round_robin(per_doc: list[list[dict]]) -> list[dict]:
    """The candidates interleaved across documents, so a short budget still covers them all."""
    out, i = [], 0
    while any(i < len(c) for c in per_doc):
        out += [c[i] for c in per_doc if i < len(c)]
        i += 1
    return out


def dedupe(candidates: list[dict], threshold: float) -> tuple[list[dict], list[dict]]:
    """Keep each candidate unless its question's embedding is more similar than `threshold` to that
    of one already kept. Returns (kept, dropped)."""
    kept, dropped = [], []
    for c in candidates:
        if any(topic_catalog.cosine(c["vector"], k["vector"]) > threshold for k in kept):
            dropped.append(c)
        else:
            kept.append(c)
    return kept, dropped


def verify(question: str) -> bool:
    """Whether the real pipeline answers `question`: retrieval, the relevance floor, the answer
    model and its found gate, exactly as for a person's question."""
    chunks = pipeline.search_kb(question, question, None)
    response = pipeline.answer_from_passages(question, chunks)
    return response is not None and response.grounded


def topic_id(question: str) -> str:
    return "t" + hashlib.sha1(" ".join(question.lower().split()).encode()).hexdigest()[:10]


def _ensure_table(name: str) -> None:
    """Create the catalog table if it does not exist. Touches no other table."""
    client = boto3.client("dynamodb", region_name=get_settings().aws_region)
    try:
        client.describe_table(TableName=name)
        return
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    print(f"Creating DynamoDB table {name} (on demand)")
    client.create_table(
        TableName=name,
        AttributeDefinitions=[
            {"AttributeName": "version", "AttributeType": "S"},
            {"AttributeName": "topic_id", "AttributeType": "S"},
        ],
        KeySchema=[
            {"AttributeName": "version", "KeyType": "HASH"},
            {"AttributeName": "topic_id", "KeyType": "RANGE"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    client.get_waiter("table_exists").wait(TableName=name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--max-calls", type=int, default=100, help="most Bedrock calls to make")
    parser.add_argument("--dry-run", action="store_true", help="list documents, estimate, make no calls")
    args = parser.parse_args()
    s = get_settings()
    if not (s.kb_id and s.bedrock_model_id):
        print("KB_ID and BEDROCK_MODEL_ID must be set.")
        return 2

    source_id = topic_catalog.data_source_id(s.kb_id)
    job = topic_catalog.latest_ingestion_job(s.kb_id, source_id)
    if job is None:
        print("The data source has no finished sync. Sync the knowledge base first.")
        return 2
    docs = _documents(s.kb_id, source_id)
    per_doc = s.topic_catalog_topics_per_doc
    most = len(docs) + len(docs) * per_doc * 3  # propose; then embed, retrieve, answer each
    print(f"{len(docs)} indexed documents; last sync {job[0]} finished {job[1]}")
    print(f"Up to {len(docs) * per_doc} candidates; at most {most} Bedrock calls without a budget, "
          f"budget {args.max_calls}")
    if args.dry_run:
        for uri in docs:
            print(f"  {uri}")
        return 0

    budget = Budget(args.max_calls)
    for client in (kb._client(), llm._client(), topic_catalog._runtime()):
        budget.watch(client)

    proposed: list[list[dict]] = []
    for uri in docs:
        if budget.left() < 1:
            print(f"Budget spent before reading {uri}")
            break
        document = _document_block(uri)
        if document is None:
            print(f"  {uri}: not a file type the model reads, or too large; skipped")
            proposed.append([])
            continue
        found = [{**c, "source_uri": uri} for c in _propose(document, per_doc, s.topic_label_max_words)]
        print(f"  {uri.rsplit('/', 1)[-1]}: {len(found)} candidates")
        proposed.append(found)

    # Each candidate costs an embedding and up to two calls to verify: embed only as many as the
    # budget can also verify, taken evenly across documents.
    candidates = _round_robin(proposed)[: max(0, budget.left()) // 3]
    for c in candidates:
        c["vector"] = topic_catalog.embed(c["question"])
    kept, duplicates = dedupe(candidates, s.topic_catalog_dedup_similarity)

    verified, rejected, unchecked = [], [], []
    for c in kept:
        if budget.left() < 2:
            unchecked.append(c)
            continue
        (verified if verify(c["question"]) else rejected).append(c)

    now = datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="seconds")
    topics = [
        (
            Topic(
                id=topic_id(c["question"]),
                label=c["label"],
                question=c["question"],
                source_uri=c["source_uri"],
                kb_version=job[0],
                verified_at=stamp,
            ),
            c["vector"],
        )
        for c in verified
    ]

    print(f"\nCandidates embedded {len(candidates)}, near-duplicates dropped {len(duplicates)}, "
          f"verified {len(verified)}, not answered {len(rejected)}, left unverified (budget) {len(unchecked)}")
    for c in duplicates:
        print(f"  duplicate:    {c['question']}")
    for c in rejected:
        print(f"  not answered: {c['question']}")
    for topic, _ in topics:
        print(f"  verified:     {topic.id}  {topic.label!r}  <- {topic.question}")
    print(f"Bedrock calls: {budget.used} of {budget.limit}")

    if not topics:
        print("Nothing verified: the catalog in use is left as it is.")
        return 1
    _ensure_table(s.topic_catalog_table)
    DynamoTopicCatalog().publish(
        CatalogMeta(
            version=now.strftime("%Y%m%dT%H%M%SZ"),
            kb_id=s.kb_id,
            data_source_id=source_id,
            ingestion_job_id=job[0],
            ingestion_job_at=job[1],
            built_at=stamp,
            count=len(topics),
        ),
        topics,
    )
    print(f"Published {len(topics)} topics to {s.topic_catalog_table}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

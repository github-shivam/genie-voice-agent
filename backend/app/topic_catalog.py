"""Topics Genie can verifiably answer, for suggesting when a knowledge-base search does not answer.

The catalog is built offline from the knowledge base itself (scripts/build_topic_catalog.py): a model
proposes topics from each document, and only those whose question the real answer pipeline answers
(retrieval, then the answer model with found=true) are kept. So nothing here is a fixed list, and
every topic offered was answered the same way the person's own question will be.

`TopicCatalog` is the interface (`nearest`). `DynamoTopicCatalog` keeps the catalog in a DynamoDB
table (TOPIC_CATALOG_TABLE) shared by every backend instance, with each topic's Titan embedding, and
ranks topics against a search by cosine similarity in memory. The catalog is never part of the
knowledge base's index, so question retrieval can never return a catalog entry as a passage.

Table layout: partition key 'version', sort key 'topic_id'. The topics of one build share a version.
The item ('meta', 'active') says which version is in use and what it was built from. A build writes
its topics first and then switches that item, so a reader never sees half a catalog.

Nothing here may break an answer: with the catalog off, missing or unreadable, or the embedding
model unavailable, there are no suggestions. Such a problem is logged once, not on every request.
"""

import json
import logging
import math
import threading
import time
from array import array
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Callable, Protocol

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from .config import get_settings

log = logging.getLogger("voice_ai_genie")

META_KEY = {"version": "meta", "topic_id": "active"}


@dataclass(frozen=True)
class Topic:
    id: str
    label: str  # short and speakable: no digits, no markdown
    question: str  # what to ask to hear about it
    source_uri: str  # the document it was proposed from
    kb_version: str  # the ingestion job the knowledge base was at when it was verified
    verified_at: str  # ISO 8601, UTC


@dataclass(frozen=True)
class CatalogMeta:
    version: str
    kb_id: str
    data_source_id: str
    ingestion_job_id: str
    ingestion_job_at: str  # when that sync finished, ISO 8601
    built_at: str
    count: int
    previous_version: str = ""


class TopicCatalog(Protocol):
    def nearest(self, query: str, k: int) -> list[Topic]:
        """Up to `k` topics most like `query`, most similar first, none below
        TOPIC_SUGGESTION_MIN_SCORE."""
        ...


# --- embeddings ---------------------------------------------------------------------------


@lru_cache
def _runtime():
    return boto3.client("bedrock-runtime", region_name=get_settings().aws_region)


def embed(text: str) -> list[float]:
    """The Titan embedding of `text`, normalized to length one (so a dot product is the cosine)."""
    resp = _runtime().invoke_model(
        modelId=get_settings().topic_embedding_model_id,
        body=json.dumps({"inputText": text, "normalize": True}),
        contentType="application/json",
        accept="application/json",
    )
    return [float(v) for v in json.loads(resp["body"].read())["embedding"]]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def pack(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def unpack(data) -> list[float]:
    raw = getattr(data, "value", data)  # boto3 returns DynamoDB binary as Binary
    vector = array("f")
    vector.frombytes(bytes(raw))
    return list(vector)


# --- the DynamoDB catalog -------------------------------------------------------------------


def _topic_item(version: str, topic: Topic, vector: list[float]) -> dict:
    item = {"version": version, "topic_id": topic.id, **asdict(topic), "embedding": pack(vector)}
    del item["id"]
    return item


def _topic_from_item(item: dict) -> tuple[Topic, list[float]]:
    topic = Topic(
        id=str(item["topic_id"]),
        label=str(item["label"]),
        question=str(item["question"]),
        source_uri=str(item.get("source_uri") or ""),
        kb_version=str(item.get("kb_version") or ""),
        verified_at=str(item.get("verified_at") or ""),
    )
    return topic, unpack(item["embedding"])


def _meta_from_item(item: dict) -> CatalogMeta:
    return CatalogMeta(
        version=str(item["active_version"]),
        kb_id=str(item.get("kb_id") or ""),
        data_source_id=str(item.get("data_source_id") or ""),
        ingestion_job_id=str(item.get("ingestion_job_id") or ""),
        ingestion_job_at=str(item.get("ingestion_job_at") or ""),
        built_at=str(item.get("built_at") or ""),
        count=int(item.get("count") or 0),
        previous_version=str(item.get("previous_version") or ""),
    )


class DynamoTopicCatalog:
    def __init__(
        self,
        resource=None,
        embedder: Callable[[str], list[float]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._resource = resource
        self._embed = embedder or embed
        self._clock = clock
        self._lock = threading.Lock()
        self._loaded_at: float | None = None
        self._meta: CatalogMeta | None = None
        self._entries: list[tuple[Topic, list[float]]] = []
        self._warned: set[str] = set()

    def _table(self):
        if self._resource is None:
            self._resource = boto3.resource("dynamodb", region_name=get_settings().aws_region)
        return self._resource.Table(get_settings().topic_catalog_table)

    def _warn_once(self, what: str, detail) -> None:
        if what not in self._warned:
            self._warned.add(what)
            log.warning(
                "Topic suggestions are off until this is fixed (%s): %s. Not-found replies give no "
                "suggestions; this is logged once.",
                what,
                detail,
            )

    # Reading ---------------------------------------------------------------------------------

    def read_meta(self) -> CatalogMeta | None:
        item = self._table().get_item(Key=META_KEY).get("Item")
        return _meta_from_item(item) if item else None

    def _read_version(self, version: str) -> list[tuple[Topic, list[float]]]:
        table, entries, start = self._table(), [], None
        while True:
            args = {"KeyConditionExpression": Key("version").eq(version)}
            if start:
                args["ExclusiveStartKey"] = start
            page = table.query(**args)
            entries += [_topic_from_item(i) for i in page.get("Items", [])]
            start = page.get("LastEvaluatedKey")
            if not start:
                return entries

    def load(self) -> tuple[CatalogMeta | None, list[tuple[Topic, list[float]]]]:
        """The catalog in use, read again once TOPIC_CATALOG_REFRESH_SECS have passed. A failed
        read keeps what was loaded before (nothing, the first time) until the next refresh."""
        refresh = get_settings().topic_catalog_refresh_secs
        with self._lock:
            now = self._clock()
            if self._loaded_at is not None and now - self._loaded_at < refresh:
                return self._meta, self._entries
            self._loaded_at = now
            try:
                meta = self.read_meta()
                entries = self._read_version(meta.version) if meta else []
            except (BotoCoreError, ClientError) as e:
                self._warn_once(f"cannot read DynamoDB table {get_settings().topic_catalog_table}", e)
                return self._meta, self._entries
            if meta is None:
                self._warn_once(
                    "no catalog has been built",
                    f"table {get_settings().topic_catalog_table} has none; run python -m scripts.build_topic_catalog",
                )
            self._meta, self._entries = meta, entries
            return meta, entries

    def nearest(self, query: str, k: int) -> list[Topic]:
        if k <= 0 or not query.strip():
            return []
        _, entries = self.load()
        if not entries:
            return []
        try:
            q = self._embed(query)
        except (BotoCoreError, ClientError) as e:
            self._warn_once(f"cannot call embedding model {get_settings().topic_embedding_model_id}", e)
            return []
        floor = get_settings().topic_suggestion_min_score
        scored = sorted(((cosine(q, v), t) for t, v in entries), key=lambda st: -st[0])
        return [t for score, t in scored if score >= floor][:k]

    # Writing (the build script) --------------------------------------------------------------

    def publish(self, meta: CatalogMeta, topics: list[tuple[Topic, list[float]]]) -> None:
        """Write a new version, switch to it, then delete versions older than the one before it, so
        an instance still reading the previous version is not left with nothing."""
        table = self._table()
        old = self.read_meta()
        with table.batch_writer() as batch:
            for topic, vector in topics:
                batch.put_item(Item=_topic_item(meta.version, topic, vector))
        previous = old.version if old else ""
        table.put_item(
            Item={
                **META_KEY,
                "active_version": meta.version,
                "previous_version": previous,
                "kb_id": meta.kb_id,
                "data_source_id": meta.data_source_id,
                "ingestion_job_id": meta.ingestion_job_id,
                "ingestion_job_at": meta.ingestion_job_at,
                "built_at": meta.built_at,
                "count": len(topics),
            }
        )
        stale = old.previous_version if old else ""
        if stale and stale not in (meta.version, previous):
            entries = self._read_version(stale)
            with table.batch_writer() as batch:
                for topic, _ in entries:
                    batch.delete_item(Key={"version": stale, "topic_id": topic.id})


@lru_cache
def _catalog() -> DynamoTopicCatalog:
    return DynamoTopicCatalog()


def get_catalog() -> TopicCatalog | None:
    """The catalog, or None when TOPIC_CATALOG_ENABLED is off."""
    return _catalog() if get_settings().topic_catalog_enabled else None


def suggest(query: str) -> list[Topic]:
    """Up to TOPIC_SUGGESTIONS_K verified topics near `query`; none when the catalog is off or
    unusable. Never raises."""
    catalog = get_catalog()
    if catalog is None:
        return []
    try:
        return catalog.nearest(query, get_settings().topic_suggestions_k)
    except Exception:
        log.exception("Topic suggestions failed; replying without them")
        return []


# --- freshness ------------------------------------------------------------------------------


@lru_cache
def _agent_client():
    return boto3.client("bedrock-agent", region_name=get_settings().aws_region)


def data_source_id(kb_id: str) -> str:
    """KB_DATA_SOURCE_ID, or the knowledge base's only data source."""
    if configured := get_settings().kb_data_source_id:
        return configured
    sources = _agent_client().list_data_sources(knowledgeBaseId=kb_id)["dataSourceSummaries"]
    if len(sources) != 1:
        raise ValueError(f"the knowledge base has {len(sources)} data sources: set KB_DATA_SOURCE_ID")
    return sources[0]["dataSourceId"]


def latest_ingestion_job(kb_id: str, source_id: str) -> tuple[str, str] | None:
    """The id of the last finished sync of the data source and when it finished, or None."""
    jobs = _agent_client().list_ingestion_jobs(
        knowledgeBaseId=kb_id,
        dataSourceId=source_id,
        filters=[{"attribute": "STATUS", "operator": "EQ", "values": ["COMPLETE"]}],
        sortBy={"attribute": "STARTED_AT", "order": "DESCENDING"},
        maxResults=1,
    )["ingestionJobSummaries"]
    if not jobs:
        return None
    return jobs[0]["ingestionJobId"], jobs[0]["updatedAt"].isoformat()


def check_at_startup() -> None:
    """Load the catalog (so a missing table or permission is reported now, once) and warn when it
    was built from an older sync than the knowledge base's last one. Runs off the startup path."""
    if not get_settings().topic_catalog_enabled:
        return
    catalog = _catalog()
    meta, entries = catalog.load()
    if meta is None:
        return  # already warned
    log.info(
        "Topic catalog: %d topics, built %s from ingestion job %s",
        len(entries),
        meta.built_at,
        meta.ingestion_job_id,
    )
    try:
        latest = latest_ingestion_job(meta.kb_id, meta.data_source_id)
    except (BotoCoreError, ClientError) as e:
        log.info("Could not read the knowledge base's last sync to check the topic catalog's age: %s", e)
        return
    if latest and latest[0] != meta.ingestion_job_id:
        log.warning(
            "The topic catalog was built from ingestion job %s, but the knowledge base was synced "
            "since (job %s, finished %s). Suggestions may be missing topics, or offer topics that "
            "changed. Run: python -m scripts.build_topic_catalog",
            meta.ingestion_job_id,
            latest[0],
            latest[1],
        )

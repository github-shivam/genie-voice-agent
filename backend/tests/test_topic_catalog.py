"""The verified topic catalog: what it suggests, how it fails, how it is published and how the
build keeps only topics the real pipeline answers."""

import logging
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError

from app import llm, pipeline, topic_catalog
from app.config import Settings
from app.kb import Chunk
from app.topic_catalog import CatalogMeta, DynamoTopicCatalog, Topic
from scripts import build_topic_catalog as build

from .conftest import MemTable

DENIED = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "InvokeModel")
MISSING = ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "GetItem")


class Db:
    def __init__(self, table=None):
        self.table = table or MemTable(["version", "topic_id"])

    def Table(self, name):
        return self.table


def _settings(monkeypatch, **kw):
    s = Settings(_env_file=None, **kw)
    monkeypatch.setattr(topic_catalog, "get_settings", lambda: s)
    return s


def _topic(i, label="speech recognition"):
    return Topic(f"t{i}", label, f"What is {label}?", "s3://b/doc.pdf", "JOB1", "2026-11-15T00:00:00+00:00")


def _meta(version, job="JOB1"):
    return CatalogMeta(version, "kb", "ds", job, "2026-11-15T00:00:00+00:00", "now", 0)


VECTORS = {
    "speech": [1.0, 0.0, 0.0],
    "latency": [0.0, 1.0, 0.0],
    "privacy": [0.0, 0.0, 1.0],
}


def _catalog(monkeypatch, embedder=None, clock=None, **kw):
    """A catalog of three topics with orthogonal embeddings."""
    _settings(monkeypatch, topic_catalog_enabled=True, **kw)
    db = Db()
    c = DynamoTopicCatalog(resource=db, embedder=embedder or VECTORS.__getitem__, clock=clock or (lambda: 0.0))
    c.publish(
        _meta("v1"),
        [(_topic(1, "speech recognition"), VECTORS["speech"]),
         (_topic(2, "voice latency"), VECTORS["latency"]),
         (_topic(3, "healthcare privacy"), VECTORS["privacy"])],
    )
    return c, db


# --- suggesting -------------------------------------------------------------------------------


def test_nearest_ranks_by_similarity_and_keeps_k(monkeypatch):
    c, _ = _catalog(monkeypatch, embedder=lambda q: [0.9, 0.4, 0.0], topic_suggestion_min_score=0.0)
    assert [t.id for t in c.nearest("anything", 2)] == ["t1", "t2"]
    assert [t.id for t in c.nearest("anything", 1)] == ["t1"]


def test_nearest_leaves_out_topics_below_the_minimum_score(monkeypatch):
    c, _ = _catalog(monkeypatch, embedder=lambda q: [0.9, 0.3, 0.0], topic_suggestion_min_score=0.5)
    assert [t.id for t in c.nearest("anything", 3)] == ["t1"]


def test_a_missing_table_gives_no_suggestions_and_one_warning(monkeypatch, caplog):
    _settings(monkeypatch, topic_catalog_enabled=True, topic_catalog_refresh_secs=0)
    table = MemTable(["version", "topic_id"])

    def missing(**kw):
        raise MISSING

    table.get_item = missing
    c = DynamoTopicCatalog(resource=Db(table), embedder=VECTORS.__getitem__)
    with caplog.at_level(logging.WARNING, "voice_ai_genie"):
        for _ in range(5):
            assert c.nearest("speech", 2) == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "cannot read DynamoDB table genie_topic_catalog" in warnings[0].getMessage()


def test_an_empty_table_is_reported_once(monkeypatch, caplog):
    _settings(monkeypatch, topic_catalog_enabled=True, topic_catalog_refresh_secs=0)
    c = DynamoTopicCatalog(resource=Db(), embedder=VECTORS.__getitem__)
    with caplog.at_level(logging.WARNING, "voice_ai_genie"):
        assert c.nearest("speech", 2) == [] and c.nearest("speech", 2) == []
    assert len([r for r in caplog.records if "no catalog has been built" in r.getMessage()]) == 1


def test_no_embedding_permission_gives_no_suggestions_and_one_warning(monkeypatch, caplog):
    def denied(text):
        raise DENIED

    c, _ = _catalog(monkeypatch, embedder=denied)
    with caplog.at_level(logging.WARNING, "voice_ai_genie"):
        assert c.nearest("speech", 2) == [] and c.nearest("latency", 2) == []
    assert len([r for r in caplog.records if "cannot call embedding model" in r.getMessage()]) == 1


def test_the_catalog_is_read_again_only_after_the_refresh_time(monkeypatch):
    now = [0.0]
    c, db = _catalog(monkeypatch, clock=lambda: now[0], topic_catalog_refresh_secs=300, topic_suggestion_min_score=0.5)
    assert [t.id for t in c.nearest("speech", 1)] == ["t1"]
    db.table.items.clear()  # the table changed; this instance still holds what it read
    now[0] = 299.0
    assert [t.id for t in c.nearest("speech", 1)] == ["t1"]
    now[0] = 301.0
    assert c.nearest("speech", 1) == []


def test_suggest_is_empty_when_the_catalog_is_off(monkeypatch):
    _settings(monkeypatch, topic_catalog_enabled=False)
    monkeypatch.setattr(topic_catalog, "_catalog", lambda: pytest.fail("the catalog must not be read"))
    assert topic_catalog.get_catalog() is None
    assert topic_catalog.suggest("speech") == []


def test_suggest_never_raises(monkeypatch):
    _settings(monkeypatch, topic_catalog_enabled=True)

    class Broken:
        def nearest(self, query, k):
            raise RuntimeError("boom")

    monkeypatch.setattr(topic_catalog, "_catalog", lambda: Broken())
    assert topic_catalog.suggest("speech") == []


def test_embeddings_survive_the_round_trip_through_dynamodb_binary():
    vector = [0.25, -0.5, 0.125]
    assert topic_catalog.unpack(topic_catalog.pack(vector)) == vector


# --- publishing -------------------------------------------------------------------------------


def test_publish_switches_versions_and_keeps_only_the_one_before(monkeypatch):
    c, db = _catalog(monkeypatch)
    c.publish(_meta("v2"), [(_topic(4), VECTORS["speech"])])
    c.publish(_meta("v3"), [(_topic(5), VECTORS["speech"])])
    versions = {k[0] for k in db.table.items if k[0] != "meta"}
    assert versions == {"v2", "v3"}  # v1 deleted; v2 kept for instances still reading it
    meta = c.read_meta()
    assert (meta.version, meta.previous_version, meta.ingestion_job_id) == ("v3", "v2", "JOB1")


# --- freshness --------------------------------------------------------------------------------


def _startup(monkeypatch, latest_job):
    c, _ = _catalog(monkeypatch)
    monkeypatch.setattr(topic_catalog, "_catalog", lambda: c)
    when = datetime(2026, 11, 16, tzinfo=timezone.utc).isoformat()
    monkeypatch.setattr(topic_catalog, "latest_ingestion_job", lambda kb, ds: (latest_job, when))


def test_startup_warns_when_the_knowledge_base_was_synced_after_the_build(monkeypatch, caplog):
    _startup(monkeypatch, "JOB2")
    with caplog.at_level(logging.WARNING, "voice_ai_genie"):
        topic_catalog.check_at_startup()
    assert any("built from ingestion job JOB1" in r.getMessage() and "JOB2" in r.getMessage() for r in caplog.records)


def test_startup_is_quiet_when_the_catalog_matches_the_last_sync(monkeypatch, caplog):
    _startup(monkeypatch, "JOB1")
    with caplog.at_level(logging.WARNING, "voice_ai_genie"):
        topic_catalog.check_at_startup()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# --- building ---------------------------------------------------------------------------------


def test_near_duplicates_are_dropped_by_embedding_similarity():
    a = {"question": "What is ASR?", "vector": [1.0, 0.0]}
    b = {"question": "What does speech recognition do?", "vector": [0.99, 0.14]}  # same meaning
    c = {"question": "What is TTS?", "vector": [0.0, 1.0]}
    kept, dropped = build.dedupe([a, b, c], threshold=0.9)
    assert kept == [a, c] and dropped == [b]


def test_only_questions_the_real_pipeline_answers_are_verified(monkeypatch):
    passages = {"What is ASR?": [Chunk("asr", 0.9, "s3://b/a.pdf")], "What is call design?": [Chunk("x", 0.9, "u")]}
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: passages.get(q, []))
    monkeypatch.setattr(
        pipeline.llm,
        "answer",
        lambda q, chunks: llm.LlmAnswer(q == "What is ASR?", "Detail." if q == "What is ASR?" else "", "Short."),
    )
    assert build.verify("What is ASR?") is True
    assert build.verify("What is call design?") is False  # passages, but found=false
    assert build.verify("What is quantum voice?") is False  # no passages: the model is not asked


class FakeProposer:
    def __init__(self, topics):
        self.topics = topics
        self.requests = []

    def converse(self, **kw):
        self.requests.append(kw)
        return {"output": {"message": {"content": [{"toolUse": {"name": "propose_topics", "input": {"topics": self.topics}}}]}}}


def test_proposals_come_from_a_forced_tool_call_and_unspeakable_labels_are_dropped(monkeypatch):
    s = Settings(_env_file=None, bedrock_model_id="m")
    monkeypatch.setattr(build, "get_settings", lambda: s)
    fake = FakeProposer(
        [
            {"label": "how speech recognition handles accents", "question": "How does ASR handle accents?"},
            {"label": "the top 5 TTS voices", "question": "Which TTS voices are best?"},  # digit
            {"label": "**latency** budgets", "question": "What is a latency budget?"},  # markdown
            {"label": "", "question": "No label?"},
        ]
    )
    monkeypatch.setattr(build.llm, "_client", lambda: fake)
    topics = build._propose({"document": {"format": "pdf", "name": "doc", "source": {"bytes": b"%PDF"}}}, count=4, label_words=6)
    assert topics == [{"label": "how speech recognition handles accents", "question": "How does ASR handle accents?"}]
    assert fake.requests[0]["toolConfig"]["toolChoice"] == {"tool": {"name": "propose_topics"}}


def test_candidates_are_interleaved_across_documents():
    docs = [[{"q": "a1"}, {"q": "a2"}], [{"q": "b1"}], [{"q": "c1"}, {"q": "c2"}]]
    assert [c["q"] for c in build._round_robin(docs)] == ["a1", "b1", "c1", "a2", "c2"]


def test_topic_ids_are_stable_for_the_same_question():
    assert build.topic_id("What is ASR?") == build.topic_id("  what is   ASR? ")
    assert build.topic_id("What is ASR?") != build.topic_id("What is TTS?")

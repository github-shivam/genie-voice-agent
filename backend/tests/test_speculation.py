import pytest
from botocore.exceptions import ClientError

from app import llm, pipeline
from app.intent import Intent
from app.kb import Chunk


@pytest.fixture
def kb(monkeypatch, speculation):
    """A fake KB that records every search and answers with the query it was given."""
    seen = {"queries": [], "boom": None}

    def retrieve(query):
        seen["queries"].append(query)
        if seen["boom"]:
            raise seen["boom"]
        return [Chunk(f"passage for: {query}", 0.9, "s3://b/a.pdf")]

    def answer(question, chunks):
        seen["passages"] = [c.text for c in chunks]
        return llm.LlmAnswer(True, "Detailed.", "Short.")

    monkeypatch.setattr(pipeline.kb, "retrieve", retrieve)
    monkeypatch.setattr(pipeline.llm, "answer", answer)
    return seen


def _intent(monkeypatch, result):
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, ctx=None: result)


def test_the_speculative_search_is_reused_for_a_self_contained_question(kb, monkeypatch):
    _intent(monkeypatch, Intent("knowledge", standalone_question="How does STT work?"))
    res = pipeline.run_chat("How does STT work?")
    assert res.grounded is True
    assert kb["queries"] == ["How does STT work?"]  # one search, started early


def test_an_empty_or_unchanged_standalone_question_also_reuses_it(kb, monkeypatch):
    _intent(monkeypatch, Intent("knowledge"))
    pipeline.run_chat("How does STT work?")
    _intent(monkeypatch, Intent("knowledge", standalone_question="  how does stt work?  "))
    pipeline.run_chat("How does STT work?")
    assert kb["queries"] == ["How does STT work?"] * 2


def test_a_rewritten_follow_up_is_searched_again_with_the_rewrite(kb, monkeypatch):
    _intent(monkeypatch, Intent("knowledge", standalone_question="What about latency in STT?"))
    pipeline.run_chat("what about latency?")
    assert "What about latency in STT?" in kb["queries"]
    assert kb["passages"] == ["passage for: What about latency in STT?"]


def test_an_incident_answer_discards_the_speculative_search(kb, monkeypatch):
    class Source:
        def get_active_p1s(self):
            return []

    monkeypatch.setattr(pipeline, "get_source", lambda: Source())
    kb["boom"] = ClientError({"Error": {"Code": "Throttling", "Message": "no"}}, "Retrieve")
    _intent(monkeypatch, Intent("p1_list"))
    res = pipeline.run_chat("any P1s?")
    assert res.kind == "incident"  # the failed search did not matter


def test_a_failed_search_that_is_used_fails_the_turn_like_a_direct_search(kb, monkeypatch):
    kb["boom"] = ClientError({"Error": {"Code": "Throttling", "Message": "no"}}, "Retrieve")
    _intent(monkeypatch, Intent("knowledge"))
    with pytest.raises(ClientError):
        pipeline.run_chat("How does STT work?")


def test_no_relevant_passages_still_means_not_found_without_the_model(kb, monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    monkeypatch.setattr(pipeline.llm, "answer", lambda *a: pytest.fail("model must not be called"))
    _intent(monkeypatch, Intent("knowledge"))
    assert pipeline.run_chat("Who won the World Cup?").grounded is False


@pytest.mark.parametrize("field, value", [("speculative_retrieval", False), ("intent_model_id", ""), ("kb_id", "")])
def test_speculation_is_off_when_disabled_or_nothing_to_search(speculation, monkeypatch, field, value):
    setattr(speculation, field, value)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: pytest.fail("must not search"))
    assert pipeline._speculate("q") is None


def test_progress_milestones_reach_the_listener(kb, monkeypatch):
    _intent(monkeypatch, Intent("knowledge"))
    seen = []
    with llm.listening(lambda kind, text: seen.append((kind, text))):
        pipeline.run_chat("How does STT work?")
    assert seen == [("progress", "searching_kb"), ("progress", "drafting")]

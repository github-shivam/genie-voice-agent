import pytest
from botocore.exceptions import ClientError

from app import llm, pipeline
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


def _search(query):
    return ("search_knowledge_base", {"query": query})


def test_the_early_search_is_reused_when_the_agent_searches_the_question(kb, agent_script):
    agent_script(_search("How does STT work?"))
    res = pipeline.run_chat("How does STT work?")
    assert res.grounded is True
    assert kb["queries"] == ["How does STT work?"]  # one search, started early


def test_the_same_question_in_other_case_or_spacing_also_reuses_it(kb, agent_script):
    agent_script(_search("  how does stt work?  "))
    pipeline.run_chat("How does STT work?")
    assert kb["queries"] == ["How does STT work?"]


def test_a_rewritten_follow_up_is_searched_again_with_the_rewrite(kb, agent_script):
    agent_script(_search("What about latency in STT?"))
    pipeline.run_chat("what about latency?")
    assert "What about latency in STT?" in kb["queries"]
    assert kb["passages"] == ["passage for: What about latency in STT?"]


def test_an_incident_answer_discards_the_early_search(kb, monkeypatch, agent_script):
    class Source:
        def get_active_p1s(self):
            return []

    monkeypatch.setattr(pipeline, "get_source", lambda: Source())
    kb["boom"] = ClientError({"Error": {"Code": "Throttling", "Message": "no"}}, "Retrieve")
    agent_script(("list_active_p1s", {}))
    res = pipeline.run_chat("any P1s?")
    assert res.kind == "incident"  # the failed search did not matter


def test_a_failed_search_that_is_used_fails_the_turn_like_a_direct_search(kb, agent_script):
    kb["boom"] = ClientError({"Error": {"Code": "Throttling", "Message": "no"}}, "Retrieve")
    agent_script(_search("How does STT work?"))
    with pytest.raises(ClientError):
        pipeline.run_chat("How does STT work?")


def test_no_relevant_passages_still_never_reach_the_answer_model(kb, monkeypatch, agent_script):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    monkeypatch.setattr(pipeline.llm, "answer", lambda *a: pytest.fail("model must not be called"))
    agent_script(
        _search("Who won the World Cup?"),
        ("respond", {"reason": "not_found", "answer": "Not something I know.", "spoken": "Not something I know."}),
    )
    assert pipeline.run_chat("Who won the World Cup?").grounded is False


@pytest.mark.parametrize("field, value", [("speculative_retrieval", False), ("agent_model_id", ""), ("kb_id", "")])
def test_speculation_is_off_when_disabled_or_nothing_to_search(speculation, monkeypatch, field, value):
    setattr(speculation, field, value)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: pytest.fail("must not search"))
    assert pipeline._speculate("q") is None


def test_progress_milestones_reach_the_listener(kb, agent_script):
    agent_script(_search("How does STT work?"))
    seen = []
    with llm.listening(lambda kind, text: seen.append((kind, text))):
        pipeline.run_chat("How does STT work?")
    assert seen == [("progress", "searching_kb"), ("progress", "drafting")]

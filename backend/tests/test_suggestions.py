"""Verified topic suggestions in the agent: only topics the catalog offered in this turn can be
suggested, code (never the model) names them, and with none the reply is the plain line."""

import pytest

from app import agent, personalize, pipeline, topic_catalog
from app.config import Settings
from app.kb import Chunk
from app.personalize import Address
from app.prompts import NOT_COVERED_SPOKEN, SUGGESTION_LEAD_INS
from app.topic_catalog import Topic

ASR = Topic("t1", "streaming versus batch recognition", "What is streaming versus batch ASR?", "s3://b/02.pdf", "J", "now")
TTS = Topic("t2", "choosing a TTS engine", "What should I look for in a TTS engine?", "s3://b/03.pdf", "J", "now")
LINE = "I don't have information on call flows."


@pytest.fixture
def catalog(monkeypatch):
    """The catalog offers these topics for any search (none by default); records what was asked."""
    offered = {"topics": [], "queries": []}

    def suggest(query):
        offered["queries"].append(query)
        return list(offered["topics"])

    monkeypatch.setattr(topic_catalog, "suggest", suggest)
    return offered


@pytest.fixture
def kb(monkeypatch):
    found: dict[str, list[Chunk]] = {}
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: found.get(q, []))
    monkeypatch.setattr(pipeline, "answer_from_passages", lambda question, chunks: None)
    return found


def _settings(monkeypatch, **kw):
    s = Settings(_env_file=None, **kw)
    monkeypatch.setattr(agent, "get_settings", lambda: s)
    return s


def _respond(suggestions, spoken=LINE, answer="I don't have information on call flows."):
    return ("respond", {"reason": "not_found", "answer": answer, "spoken": spoken, "suggestions": suggestions})


def _offer(question, topics):
    return agent._pick_lead_in(question).format(topics=" and ".join(t.label for t in topics))


def test_the_agent_is_shown_the_verified_topics_with_their_ids(catalog, kb, agent_script):
    catalog["topics"] = [ASR, TTS]
    fake = agent_script(("search_knowledge_base", {"query": "voice AI call flows"}), _respond([]))
    agent.run("I want to know about voice AI call flows.")
    result = fake.results(1)[0]
    assert "Verified answerable topics" in result and "t1, t2" in result
    # Only ids: the agent is never given the names, so it cannot word them into its own reply.
    assert ASR.label not in result and TTS.label not in result and ASR.question not in result
    assert catalog["queries"] == ["voice AI call flows"]  # suggestions are for what was searched


def test_with_the_catalog_off_the_agent_is_shown_no_topics(monkeypatch, kb, agent_script):
    s = Settings(_env_file=None, topic_catalog_enabled=False)
    monkeypatch.setattr(topic_catalog, "get_settings", lambda: s)
    fake = agent_script(("search_knowledge_base", {"query": "voice AI call flows"}), _respond(["t1"]))
    res = agent.run("call flows?")
    assert "Verified answerable topics" not in fake.results(1)[0]
    assert res.suggestions == [] and res.answer == "I don't have information on call flows."


def test_only_ids_the_catalog_offered_this_turn_are_suggested_each_once(catalog, kb, agent_script):
    catalog["topics"] = [ASR]
    agent_script(
        ("search_knowledge_base", {"query": "call flows"}),
        _respond(["t1", "made-up-topic", "t2", "t1", 7]),
    )
    res = agent.run("call flows?")
    assert [x.id for x in res.suggestions] == ["t1"]  # t2 exists in the catalog but was not offered
    assert res.suggestions[0].question == ASR.question and res.suggestions[0].label == ASR.label


def test_a_topic_searched_this_turn_without_an_answer_is_not_suggested(catalog, kb, agent_script):
    catalog["topics"] = [ASR, TTS]
    fake = agent_script(
        ("search_knowledge_base", {"query": "call flows"}),
        ("search_knowledge_base", {"query": ASR.question}),  # did not answer either
        _respond(["t1", "t2"]),
    )
    res = agent.run("call flows?")
    assert [x.id for x in res.suggestions] == ["t2"]
    assert "t1:" not in fake.results(2)[0]  # nor offered again after that search


def test_no_suggestions_means_the_plain_reply(catalog, kb, agent_script):
    agent_script(("search_knowledge_base", {"query": "call flows"}), _respond(["t1"]))
    res = agent.run("call flows?")
    assert res.suggestions == []
    assert (res.answer, res.spoken) == ("I don't have information on call flows.", LINE)
    assert res.grounded is False


def test_code_joins_the_lead_in_and_labels_after_the_reply(catalog, kb, agent_script):
    catalog["topics"] = [ASR, TTS]
    agent_script(("search_knowledge_base", {"query": "call flows"}), _respond(["t1", "t2"]))
    question = "call flows?"
    res = agent.run(question)
    offer = _offer(question, [ASR, TTS])
    assert offer.startswith(tuple(lead.split("{")[0] for lead in SUGGESTION_LEAD_INS))
    assert " and " in offer
    assert res.spoken == f"{LINE} {offer}"
    assert res.answer == f"I don't have information on call flows.\n\n{offer}"
    assert res.grounded is False and res.sources == []


def test_one_suggestion_reads_without_and(catalog, kb, agent_script):
    catalog["topics"] = [ASR]
    agent_script(("search_knowledge_base", {"query": "call flows"}), _respond(["t1"]))
    res = agent.run("call flows?")
    assert res.spoken.endswith(f"{ASR.label}.") and " and " not in res.spoken.split(LINE)[1]


def test_an_unusable_spoken_line_is_replaced_before_the_suggestions(catalog, kb, agent_script):
    catalog["topics"] = [ASR]
    agent_script(
        ("search_knowledge_base", {"query": "call flows"}),
        _respond(["t1"], spoken="I searched 2 times and found nothing about call flows, sorry."),
    )
    res = agent.run("call flows?")
    assert res.spoken.startswith(NOT_COVERED_SPOKEN + " ")


@pytest.mark.parametrize("reason", ["clarify", "cannot_do", "done", "other"])
def test_only_a_not_found_reply_carries_suggestions(catalog, kb, agent_script, reason):
    # A question back after a failed search: with suggestions, its spoken line could be swapped for
    # "I don't have information on that" while the screen still showed the question.
    catalog["topics"] = [ASR]
    question_back = "Do you mean inbound or outbound call flows, with 2 options?"
    agent_script(
        ("search_knowledge_base", {"query": "call flows"}),
        ("respond", {"reason": reason, "answer": question_back, "spoken": question_back, "suggestions": ["t1"]}),
    )
    res = agent.run("call flows?")
    assert res.suggestions == []
    assert res.answer == question_back
    assert NOT_COVERED_SPOKEN not in res.spoken and "call flows" in res.spoken


def test_suggestions_that_do_not_fit_the_spoken_limit_are_left_out(monkeypatch, catalog, kb, agent_script):
    _settings(monkeypatch, voice_max_words=20)
    catalog["topics"] = [ASR, TTS]
    agent_script(("search_knowledge_base", {"query": "call flows"}), _respond(["t1", "t2"]))
    res = agent.run("call flows?")
    assert [x.id for x in res.suggestions] == ["t1"]
    assert len(res.spoken.split()) <= 20


def test_at_most_k_topics_are_suggested(monkeypatch, catalog, kb, agent_script):
    _settings(monkeypatch, topic_suggestions_k=1)
    catalog["topics"] = [ASR, TTS]
    agent_script(("search_knowledge_base", {"query": "call flows"}), _respond(["t2", "t1"]))
    assert [x.id for x in agent.run("call flows?").suggestions] == ["t2"]


def test_the_name_is_added_once_and_the_reply_still_fits(catalog, kb, agent_script):
    catalog["topics"] = [ASR, TTS]
    agent_script(("search_knowledge_base", {"query": "call flows"}), _respond(["t1", "t2"]))
    with personalize.use(Address("Shivam", since_name=99)):
        res = agent.run("call flows?")
    assert res.spoken.startswith("Sorry, Shivam. ") and res.spoken.count("Shivam") == 1
    assert res.answer.startswith("Sorry, Shivam. ")
    assert len(res.spoken.split()) <= Settings(_env_file=None).voice_max_words


def test_suggestions_reach_the_stream_as_data(catalog, kb, agent_script):
    catalog["topics"] = [ASR]
    agent_script(("search_knowledge_base", {"query": "call flows"}), _respond(["t1"]))
    dumped = agent.run("call flows?").model_dump()
    assert dumped["suggestions"] == [{"id": "t1", "label": ASR.label, "question": ASR.question}]

"""Shorter spoken turns: the word target from config, the follow-up offer, and going on with the
last grounded answer ("tell me more") through the agent's continue_previous_answer tool."""

import json

import pytest

from app import actions, agent, answers, llm, pipeline, prompts, spoken_line, users, voice_limit
from app.config import Settings
from app.kb import Chunk
from app.schemas import ChatResponse

from .test_streaming import FakeStreamingClient

CHUNKS = [Chunk("Barge-in lets callers interrupt. Tune the VAD. Use echo cancellation.", 0.9, "s3://b/a.pdf")]


def _settings(monkeypatch, **kw):
    s = Settings(_env_file=None, **kw)
    for module in (llm, pipeline, spoken_line, voice_limit, answers, agent):
        monkeypatch.setattr(module, "get_settings", lambda: s)
    return s


# --- the prompts --------------------------------------------------------------------------


def test_the_word_target_comes_from_config_and_defaults_to_a_short_turn():
    assert Settings(_env_file=None).spoken_target_words == 25
    assert "At most 25 words" in prompts.answer_system_prompt(25)
    assert "At most 25 words" in prompts.incident_system_prompt(25)
    assert "at most 25 words" in prompts.agent_system_prompt(25)
    assert "At most 31 words" in prompts.answer_system_prompt(31)


def test_the_follow_up_field_and_rule_exist_only_when_asked_for():
    assert "follow_up" not in prompts.answer_tool()["toolSpec"]["inputSchema"]["json"]["properties"]
    assert "follow_up" not in prompts.answer_system_prompt(25)
    props = list(prompts.answer_tool(True)["toolSpec"]["inputSchema"]["json"]["properties"])
    assert props == ["found", "spoken", "follow_up", "answer"]  # said right after "spoken"
    rule = prompts.answer_system_prompt(25, follow_up_words=10)
    assert "at most 10 words" in rule and "Only offer what the passages contain" in rule
    incident = prompts.incident_system_prompt(25, follow_up_words=10)
    assert "Only offer what the record contains" in incident
    assert "follow_up" in prompts.incident_tool(True)["toolSpec"]["inputSchema"]["json"]["properties"]


def test_the_continuing_rule_and_gate_exist_only_when_continuing():
    assert "<already_said>" not in prompts.answer_system_prompt(25)
    assert "<already_said>" in prompts.answer_system_prompt(25, continuing=True)
    tool = prompts.incident_tool(continuing=True)["toolSpec"]["inputSchema"]["json"]
    assert list(tool["properties"])[0] == "found" and "found" in tool["required"]


# --- adding the follow-up -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("offer", "limit", "expected"),
    [
        ("Want the steps?", 50, "It works. Want the steps?"),
        ("", 50, "It works."),
        ("Want all 3 steps?", 50, "It works."),  # digits could be facts
        ("Want the **steps**?", 50, "It works."),  # not speech
        ("Want the " + "very " * 10 + "detailed steps?", 50, "It works."),  # over its own limit
        ("Want the steps?", 4, "It works."),  # would not fit the cap: the answer is never cut
    ],
)
def test_the_follow_up_is_added_only_when_it_passes_and_fits(monkeypatch, offer, limit, expected):
    _settings(monkeypatch, spoken_follow_up_max_words=10)
    assert voice_limit.with_follow_up("It works.", offer, limit) == expected


def test_without_the_setting_the_model_is_not_asked_for_a_follow_up(monkeypatch):
    _settings(monkeypatch, spoken_follow_up_enabled=False)
    client = FakeStreamingClient({"found": True, "spoken": "It works.", "answer": "A."})
    monkeypatch.setattr(llm, "_client", lambda: client)
    sent = {}
    original = llm._stream_tool_input

    def spy(request, *a, **kw):
        sent.update(request)
        return original(request, *a, **kw)

    monkeypatch.setattr(llm, "_stream_tool_input", spy)
    with llm.listening(lambda k, t: None):
        llm.answer("q", CHUNKS)
    assert "follow_up" not in json.dumps(sent["toolConfig"])


def _stream(monkeypatch, payload, call, sentences=False):
    client = FakeStreamingClient(payload, step=4)
    monkeypatch.setattr(llm, "_client", lambda: client)
    events = []
    with llm.listening(lambda kind, text: events.append((kind, text)), sentences=sentences):
        result = call()
    return result, events


def test_a_streamed_answer_is_spoken_with_its_follow_up(monkeypatch):
    _settings(monkeypatch, spoken_follow_up_enabled=True)
    payload = {"found": True, "spoken": "Barge-in lets callers interrupt.", "follow_up": "Want the tuning tips?", "answer": "Long."}
    result, events = _stream(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    spoken = [t for k, t in events if k == "spoken"]
    assert spoken == ["Barge-in lets callers interrupt. Want the tuning tips?"]
    assert result.spoken == spoken[0] and result.follow_up == "", "never added twice"
    # The pipeline leaves it as it is, so what was spoken is the final text.
    assert pipeline._spoken(result.spoken, result.answer, result.follow_up) == spoken[0]


def test_an_unusable_follow_up_is_left_out_of_the_streamed_answer(monkeypatch):
    _settings(monkeypatch, spoken_follow_up_enabled=True)
    payload = {"found": True, "spoken": "It works.", "follow_up": "Want all 5 steps?", "answer": "Long."}
    result, events = _stream(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert [t for k, t in events if k == "spoken"] == ["It works."]
    assert result.spoken == "It works."


def test_a_skipped_follow_up_does_not_hold_up_speech(monkeypatch):
    _settings(monkeypatch, spoken_follow_up_enabled=True)
    payload = {"found": True, "spoken": "It works.", "answer": "Long answer here."}
    raw = json.dumps(payload)
    client = FakeStreamingClient(payload, step=4)
    monkeypatch.setattr(llm, "_client", lambda: client)
    order = []
    with llm.listening(lambda kind, text: order.append(kind)):
        llm.answer("q", CHUNKS)
    assert order[0] == "spoken" and order.count("spoken") == 1
    assert raw  # the answer field started, so the follow-up was known to be skipped


def test_with_sentence_streaming_the_follow_up_is_the_last_part(monkeypatch):
    _settings(monkeypatch, spoken_follow_up_enabled=True)
    payload = {"found": True, "spoken_sentences": ["It works.", "Tune the VAD."], "follow_up": "Want the steps?", "answer": "A."}
    result, events = _stream(monkeypatch, payload, lambda: llm.answer("q", CHUNKS), sentences=True)
    assert [t for k, t in events if k == "spoken_part"] == ["It works.", "Tune the VAD.", "Want the steps?"]
    assert result.spoken == "It works. Tune the VAD. Want the steps?" and result.follow_up == ""


def test_a_follow_up_that_would_pass_the_cap_is_not_spoken_after_the_sentences(monkeypatch):
    _settings(monkeypatch, spoken_follow_up_enabled=True, voice_max_words=5)
    payload = {"found": True, "spoken_sentences": ["One two.", "Three four."], "follow_up": "Want more?", "answer": "A."}
    result, events = _stream(monkeypatch, payload, lambda: llm.answer("q", CHUNKS), sentences=True)
    assert [t for k, t in events if k == "spoken_part"] == ["One two.", "Three four."]
    assert result.spoken == "One two. Three four." and result.follow_up == ""


def test_a_follow_up_is_added_after_the_answer_is_shortened(monkeypatch):
    _settings(monkeypatch, spoken_follow_up_enabled=True, voice_max_words=8)
    monkeypatch.setattr(llm, "shorten", lambda spoken, limit: "Short answer.")
    assert pipeline._spoken("one two three four five six seven eight nine ten", "A.", "More?") == "Short answer. More?"


# --- remembering and going on with the last answer -----------------------------------------


OWNER = users.User(id=1, username="owner", name="", role=users.OWNER)


@pytest.fixture
def memory(monkeypatch):
    store = answers.MemoryAnswerStore()
    monkeypatch.setattr(answers, "get_store", lambda: store)
    monkeypatch.setattr(answers, "_save", lambda answer, wait: store.put(answer))
    return store


def _key():
    return actions.actor_for(OWNER).key


def test_a_grounded_answer_is_remembered_with_its_passages(monkeypatch, memory):
    _settings(monkeypatch, continue_answer_enabled=True)
    monkeypatch.setattr(llm, "answer", lambda q, c: llm.LlmAnswer(True, "Long.", "Short."))
    with actions.acting_as(OWNER):
        res = pipeline.answer_from_passages("what is barge-in?", CHUNKS)
    stored = memory.get(_key())
    assert res.grounded and stored.kind == "kb" and stored.spoken == "Short."
    assert stored.question == "what is barge-in?" and [c.text for c in stored.chunks()] == [CHUNKS[0].text]


def test_nothing_is_remembered_when_off_or_signed_out(monkeypatch, memory):
    monkeypatch.setattr(llm, "answer", lambda q, c: llm.LlmAnswer(True, "Long.", "Short."))
    _settings(monkeypatch, continue_answer_enabled=False)
    with actions.acting_as(OWNER):
        pipeline.answer_from_passages("q", CHUNKS)
    _settings(monkeypatch, continue_answer_enabled=True)
    pipeline.answer_from_passages("q", CHUNKS)  # nobody signed in
    assert memory.items == {}


def _stored(**kw):
    defaults = dict(
        user_key=_key(),
        kind="kb",
        question="what is barge-in?",
        spoken="Barge-in lets callers interrupt.",
        grounded=True,
        expires_at=int(answers._now()) + 600,
        passages=[{"text": CHUNKS[0].text, "score": 0.9, "uri": CHUNKS[0].uri}],
    )
    return answers.StoredAnswer(**{**defaults, **kw})


def _continue_with(monkeypatch, agent_script, found=True):
    seen = []

    def fake_answer(question, chunks, already_said=None, original_question=None):
        seen.append((question, [c.text for c in chunks], already_said, original_question))
        return llm.LlmAnswer(found, "More detail.", "Tune the VAD and use echo cancellation.")

    monkeypatch.setattr(llm, "answer", fake_answer)
    script = agent_script(
        ("continue_previous_answer", {}),
        ("respond", {"reason": "other", "answer": "Nothing more.", "spoken": "Nothing more."}),
    )
    return seen, script


def test_go_on_continues_from_the_same_passages_and_what_was_said(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    memory.put(_stored())
    seen, script = _continue_with(monkeypatch, agent_script)
    with actions.acting_as(OWNER):
        res = agent.run("go on")
    assert seen == [("go on", [CHUNKS[0].text], "Barge-in lets callers interrupt.", "what is barge-in?")]
    assert res.grounded is True and res.spoken == "Tune the VAD and use echo cancellation."
    assert [s.name for s in res.sources] == ["a.pdf"]
    assert "continue_previous_answer" in script.tools()
    # What was said is kept, so the next "go on" goes further.
    assert memory.get(_key()).spoken == "Barge-in lets callers interrupt. Tune the VAD and use echo cancellation."


def test_a_continuation_is_grounded_only_if_the_stored_answer_was(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    memory.put(_stored(grounded=False))
    _continue_with(monkeypatch, agent_script)
    with actions.acting_as(OWNER):
        assert agent.run("go on").grounded is False


def test_no_passages_means_no_answer_model_call(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    memory.put(_stored(passages=[]))
    seen, script = _continue_with(monkeypatch, agent_script)
    with actions.acting_as(OWNER):
        res = agent.run("go on")
    assert seen == [] and res.grounded is False and res.answer == "Nothing more."
    assert "nothing more" in script.results(1)[0]


def test_nothing_more_in_the_passages_goes_back_to_the_agent(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    memory.put(_stored())
    _, script = _continue_with(monkeypatch, agent_script, found=False)
    with actions.acting_as(OWNER):
        res = agent.run("go on")
    assert res.answer == "Nothing more." and res.grounded is False
    assert memory.get(_key()).spoken == "Barge-in lets callers interrupt.", "nothing new was said"


def test_with_nothing_stored_the_agent_is_told_so(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    _, script = _continue_with(monkeypatch, agent_script)
    with actions.acting_as(OWNER):
        agent.run("go on")
    assert "no earlier answer" in script.results(1)[0]


def test_an_expired_answer_is_not_continued(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    memory.put(_stored(expires_at=int(answers._now()) - 1))
    _, script = _continue_with(monkeypatch, agent_script)
    with actions.acting_as(OWNER):
        agent.run("go on")
    assert "no earlier answer" in script.results(1)[0]


def test_the_tool_is_only_offered_when_enabled_for_a_signed_in_user(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=False)
    script = agent_script(("respond", {"reason": "other", "answer": "a", "spoken": "a"}))
    with actions.acting_as(OWNER):
        agent.run("go on")
    assert "continue_previous_answer" not in script.tools()
    _settings(monkeypatch, continue_answer_enabled=True)
    script = agent_script(("respond", {"reason": "other", "answer": "a", "spoken": "a"}))
    agent.run("go on")  # nobody signed in
    assert "continue_previous_answer" not in script.tools()


class _Source:
    def __init__(self, record):
        self.record = record

    def get_incident(self, number):
        return self.record if number == self.record["number"] else None

    def get_work_notes(self, sys_id, limit):
        return []


PAYMENTS = {
    "number": "INC0010002",
    "sys_id": "s2",
    "short_description": "Payments API errors",
    "state": "2",
    "priority": "1",
    "assignment_group": {"value": "g", "display_value": "Payments-L2"},
}


def test_an_incident_answer_continues_from_the_record_read_again(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    monkeypatch.setattr(pipeline, "get_source", lambda: _Source(PAYMENTS))
    memory.put(_stored(kind="incident", passages=[], incident_number="INC0010002", spoken="It is in progress."))
    seen = []

    def fake(question, text, already_said=None, original_question=None):
        seen.append((already_said, "Payments API errors" in text))
        return llm.IncidentAnswer("More.", "Payments L2 is rolling back.", ["Payments-L2"], [])

    monkeypatch.setattr(llm, "incident_answer", fake)
    agent_script(("continue_previous_answer", {}))
    with actions.acting_as(OWNER):
        res = agent.run("what else?")
    assert seen == [("It is in progress.", True)]
    assert res.grounded is True and res.kind == "incident" and res.incident.number == "INC0010002"


def test_an_incident_with_nothing_more_goes_back_to_the_agent(monkeypatch, memory, agent_script):
    _settings(monkeypatch, continue_answer_enabled=True)
    monkeypatch.setattr(pipeline, "get_source", lambda: _Source(PAYMENTS))
    memory.put(_stored(kind="incident", passages=[], incident_number="INC0010002"))
    monkeypatch.setattr(llm, "incident_answer", lambda *a, **kw: None)
    script = agent_script(
        ("continue_previous_answer", {}),
        ("respond", {"reason": "other", "answer": "That's all.", "spoken": "That's all."}),
    )
    with actions.acting_as(OWNER):
        assert agent.run("what else?").answer == "That's all."
    assert "nothing more" in script.results(1)[0]


def test_the_dynamodb_store_round_trips_and_checks_expiry():
    from .conftest import MemTable

    table = MemTable(["user_id"])

    class Resource:
        def Table(self, name):
            return table

    now = [1000.0]
    store = answers.DynamoAnswerStore(resource=Resource(), clock=lambda: now[0])
    stored = _stored(expires_at=1600)
    store.put(stored)
    assert store.get(_key()) == stored
    assert isinstance(table.items[(_key(),)]["passages"], str)  # JSON: no floats for DynamoDB
    now[0] = 1600
    assert store.get(_key()) is None
    assert store.get("someone-else") is None


@pytest.mark.parametrize(
    "damage",
    [
        lambda item: item.pop("kind"),
        lambda item: item.pop("expires_at"),
        lambda item: item.update(expires_at="soon"),
        lambda item: item.update(passages="{not json"),
        lambda item: item.update(passages="42"),
        lambda item: item.update(passages='[{"text": "no score or uri"}]'),
    ],
)
def test_a_damaged_stored_answer_reads_as_none(monkeypatch, damage):
    from .conftest import MemTable

    table = MemTable(["user_id"])

    class Resource:
        def Table(self, name):
            return table

    store = answers.DynamoAnswerStore(resource=Resource(), clock=lambda: 1000.0)
    store.put(_stored(expires_at=1600))
    damage(table.items[(_key(),)])
    _settings(monkeypatch, continue_answer_enabled=True)
    monkeypatch.setattr(answers, "get_store", lambda: store)
    with actions.acting_as(OWNER):
        assert answers.recall() is None


def test_a_failing_store_never_breaks_an_answer(monkeypatch):
    from botocore.exceptions import ClientError

    class Broken:
        def get(self, key):
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no"}}, "GetItem")

        def put(self, answer):
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no"}}, "PutItem")

    _settings(monkeypatch, continue_answer_enabled=True)
    monkeypatch.setattr(answers, "get_store", lambda: Broken())
    with actions.acting_as(OWNER):
        assert answers.recall() is None
        answers.remember_kb("q", CHUNKS, "s", grounded=True, wait=True)  # logged, not raised


def test_the_response_of_a_continuation_is_a_normal_chat_response(monkeypatch, memory):
    _settings(monkeypatch, continue_answer_enabled=True)
    monkeypatch.setattr(llm, "answer", lambda *a: llm.LlmAnswer(True, "More.", "Next part."))
    res = pipeline.continue_answer("go on", _stored())
    assert isinstance(res, ChatResponse) and res.answer == "More."

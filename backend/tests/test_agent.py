import pytest
from botocore.exceptions import ClientError

from app import agent, llm, personalize, pipeline, turn
from app.config import Settings
from app.conversation import conversation as chat_history
from app.kb import Chunk
from app.personalize import Address
from app.prompts import NOT_FOUND_TEXT, agent_system_prompt
from app.schemas import HistoryTurn

THROTTLED = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Converse")

PAYMENTS = {
    "number": "INC0010002",
    "sys_id": "s2",
    "short_description": "Payments API returning 503 errors",
    "state": "2",
    "priority": "1",
    "assignment_group": {"value": "g", "display_value": "Payments-L2"},
}
PAYMENTS_REPORT = {
    **PAYMENTS,
    "number": "INC0010007",
    "sys_id": "s7",
    "short_description": "Payments report export timed out",
    "state": "6",
    "priority": "3",
}
VPN = {
    **PAYMENTS,
    "number": "INC0010004",
    "sys_id": "s4",
    "short_description": "Global VPN outage",
    "assignment_group": {"value": "n", "display_value": "Network-Ops"},
}


class Source:
    def __init__(self, *incidents):
        self.incidents = {i["number"]: i for i in incidents}

    def get_incident(self, number):
        return self.incidents.get(number)

    def get_work_notes(self, sys_id, limit):
        return []

    def get_active_p1s(self):
        return [i for i in self.incidents.values() if i["priority"] == "1"]

    def get_recent_incidents(self, days=7):
        return list(self.incidents.values())


@pytest.fixture
def kb(monkeypatch):
    """A fake KB: `found` maps a query to passages (none otherwise). Records every search and the
    passages the answer model was given."""
    seen = {"queries": [], "found": {}, "answered": []}

    def retrieve(query):
        seen["queries"].append(query)
        return seen["found"].get(query, [])

    def answer(question, chunks):
        seen["answered"].append((question, [c.text for c in chunks]))
        return llm.LlmAnswer(True, "Detailed.", "Short.")

    monkeypatch.setattr(pipeline.kb, "retrieve", retrieve)
    monkeypatch.setattr(pipeline.llm, "answer", answer)
    return seen


@pytest.fixture
def incidents(monkeypatch):
    source = Source(PAYMENTS, PAYMENTS_REPORT, VPN)
    monkeypatch.setattr(pipeline, "get_source", lambda: source)
    asked = []

    def answer(question, text):
        asked.append((question, text))
        return llm.IncidentAnswer("Report.", "Spoken report.", [], [])

    monkeypatch.setattr(pipeline.llm, "incident_answer", answer)
    return asked


def _passage(text="passage"):
    return [Chunk(text, 0.9, "s3://b/doc.pdf")]


def _settings(monkeypatch, **fields):
    s = Settings(_env_file=None, **fields)
    monkeypatch.setattr(agent, "get_settings", lambda: s)
    return s


# --- one step, as for most questions ------------------------------------------------------


def test_a_kb_question_takes_one_agent_call_and_is_answered_from_the_passages(kb, agent_script):
    kb["found"]["How does STT work?"] = _passage()
    fake = agent_script(("search_knowledge_base", {"query": "How does STT work?"}))
    res = pipeline.run_chat("How does STT work?")
    assert (res.grounded, res.answer, res.spoken, res.kind) == (True, "Detailed.", "Short.", "kb")
    assert [s.name for s in res.sources] == ["doc.pdf"]
    assert len(fake.requests) == 1
    req = fake.requests[0]
    assert fake.choice() == {"any": {}}  # the model must call a tool, and picks which
    defaults = Settings(_env_file=None)
    assert req["system"] == [
        {"text": agent_system_prompt(defaults.spoken_target_words, defaults.respond_capabilities_enabled)}
    ]
    assert "temperature" not in req["inferenceConfig"]
    assert fake.text().endswith("Question: How does STT work?")
    assert "Incident discussed in the previous answer: none" in fake.text()


def test_read_tools_are_always_offered_and_change_tools_are_not_by_default(kb, agent_script):
    kb["found"]["q"] = _passage()
    fake = agent_script(("search_knowledge_base", {"query": "q"}))
    pipeline.run_chat("q")
    assert fake.tools() == [
        "search_knowledge_base", "get_incident", "find_incidents", "list_active_p1s", "respond",
    ]
    assert "Changing incidents: not available for this user." in fake.text()


def test_the_agent_sees_the_conversation_and_its_rewritten_query_is_searched(kb, agent_script):
    kb["found"]["What about latency in speech to text?"] = _passage("latency")
    fake = agent_script(("search_knowledge_base", {"query": "What about latency in speech to text?"}))
    history = [
        HistoryTurn(role="user", text="How does speech to text work?"),
        HistoryTurn(role="assistant", text="It turns audio into text."),
    ]
    with chat_history(history):
        res = pipeline.run_chat("what about latency?")
    assert "Conversation so far:\nUser: How does speech to text work?" in fake.text()
    assert kb["queries"] == ["What about latency in speech to text?"]
    # The answer model still answers the question as it was asked, with the passages found.
    assert kb["answered"] == [("what about latency?", ["latency"])]
    assert res.grounded is True


def test_progress_milestones_reach_the_listener(kb, agent_script):
    kb["found"]["q"] = _passage()
    agent_script(("search_knowledge_base", {"query": "q"}))
    seen = []
    with llm.listening(lambda kind, text: seen.append((kind, text))):
        pipeline.run_chat("q")
    assert seen == [("progress", "searching_kb"), ("progress", "drafting")]


# --- several steps ------------------------------------------------------------------------


def test_nothing_found_goes_back_to_the_agent_which_replies_without_the_answer_model(kb, monkeypatch, agent_script):
    monkeypatch.setattr(pipeline.llm, "answer", lambda *a: pytest.fail("answer model must not be called"))
    fake = agent_script(
        ("search_knowledge_base", {"query": "Who won the World Cup?"}),
        ("respond", {"reason": "not_found", "answer": "I can only help with voice AI and incidents.", "spoken": "I can only help with voice AI and incidents."}),
    )
    res = pipeline.run_chat("Who won the World Cup?")
    assert res.grounded is False and res.sources == [] and res.kind == "kb"
    assert res.answer == "I can only help with voice AI and incidents."
    assert fake.results(1) == ['The knowledge base has nothing relevant to "Who won the World Cup?".']


def test_the_agent_can_try_again_with_other_words(kb, agent_script):
    kb["found"]["barge-in"] = _passage("barge-in passage")
    fake = agent_script(
        ("search_knowledge_base", {"query": "talking over the bot"}),
        ("search_knowledge_base", {"query": "barge-in"}),
    )
    res = pipeline.run_chat("can people talk over the bot?")
    assert res.grounded is True
    assert kb["queries"] == ["talking over the bot", "barge-in"]
    assert len(fake.requests) == 2


def test_passages_that_do_not_answer_are_reported_to_the_agent(kb, monkeypatch, agent_script):
    kb["found"]["q"] = _passage()
    monkeypatch.setattr(pipeline.llm, "answer", lambda q, c: llm.LlmAnswer(False, "", ""))
    fake = agent_script(
        ("search_knowledge_base", {"query": "q"}),
        ("respond", {"reason": "not_found", "answer": "Not in the knowledge base.", "spoken": "Not there."}),
    )
    assert pipeline.run_chat("q").grounded is False
    assert "do not answer the question" in fake.results(1)[0]


def test_a_query_already_searched_is_not_searched_again(kb, agent_script):
    fake = agent_script(
        ("search_knowledge_base", {"query": "Foo"}),
        ("search_knowledge_base", {"query": " foo "}),
        ("respond", {"reason": "not_found", "answer": "No.", "spoken": "No."}),
    )
    pipeline.run_chat("foo?")
    assert kb["queries"] == ["Foo"]
    assert "already searched" in fake.results(2)[0]


def test_an_unknown_tool_is_reported_back(kb, agent_script):
    kb["found"]["q"] = _passage()
    fake = agent_script(("delete_everything", {}), ("search_knowledge_base", {"query": "q"}))
    assert pipeline.run_chat("q").grounded is True
    assert "no tool called" in fake.results(1)[0]


# --- limits ---------------------------------------------------------------------------------


def test_the_last_allowed_step_can_only_reply(kb, monkeypatch, agent_script):
    _settings(monkeypatch, agent_max_steps=2)
    fake = agent_script(
        ("search_knowledge_base", {"query": "a"}),
        ("respond", {"reason": "not_found", "answer": "Not found.", "spoken": "Not found."}),
    )
    assert pipeline.run_chat("a").answer == "Not found."
    assert fake.choice(0) == {"any": {}}
    assert fake.choice(1) == {"tool": {"name": "respond"}}


def test_the_time_budget_makes_the_next_step_a_reply(kb, monkeypatch, agent_script):
    _settings(monkeypatch, agent_max_steps=5, agent_time_budget_secs=10)
    now = [0.0]
    monkeypatch.setattr(agent, "_clock", lambda: now[0])

    def slow_retrieve(query):
        now[0] += 11  # the search took longer than the whole budget
        return []

    monkeypatch.setattr(pipeline.kb, "retrieve", slow_retrieve)
    fake = agent_script(
        ("search_knowledge_base", {"query": "a"}),
        ("respond", {"reason": "not_found", "answer": "Not found.", "spoken": "Not found."}),
    )
    pipeline.run_chat("a")
    assert fake.choice(1) == {"tool": {"name": "respond"}}


def test_running_out_of_steps_without_an_answer_falls_back_to_the_kb(kb, monkeypatch, agent_script):
    # The forced reply was unusable (no answer), so the steps run out.
    _settings(monkeypatch, agent_max_steps=1)
    agent_script(("respond", {"reason": "other", "answer": "", "spoken": ""}))
    assert pipeline.run_chat("q").answer == NOT_FOUND_TEXT
    assert kb["queries"] == ["q"]


# --- when the agent model cannot decide -----------------------------------------------------


def test_an_agent_model_failure_answers_from_the_kb_as_asked(kb, agent_script):
    kb["found"]["How does STT work?"] = _passage()
    agent_script(THROTTLED)
    res = pipeline.run_chat("How does STT work?")
    assert res.grounded is True and kb["queries"] == ["How does STT work?"]


def test_a_failure_after_searching_the_question_does_not_search_it_again(kb, agent_script):
    agent_script(("search_knowledge_base", {"query": "q"}), THROTTLED)
    assert pipeline.run_chat("q").answer == NOT_FOUND_TEXT
    assert kb["queries"] == ["q"]


def test_a_reply_without_a_tool_call_answers_from_the_kb(kb, agent_script):
    agent_script({"text": "I think the answer is 42."})
    res = pipeline.run_chat("q")
    assert res.answer == NOT_FOUND_TEXT  # the model's free text is never shown
    assert kb["queries"] == ["q"]


def test_without_an_agent_model_every_question_goes_to_the_kb(kb, monkeypatch, agent_script):
    _settings(monkeypatch, agent_model_id="")
    fake = agent_script()
    pipeline.run_chat("q")
    assert fake.requests == [] and kb["queries"] == ["q"]


def test_a_cancelled_turn_stops_before_the_agent_model(kb, agent_script):
    fake = agent_script(("search_knowledge_base", {"query": "q"}))
    with turn.cancellable(lambda: True), pytest.raises(turn.TurnCancelled):
        pipeline.run_chat("q")
    assert fake.requests == []


def test_a_turn_cancelled_while_the_agent_decides_stops_before_any_tool(kb, agent_script):
    cancelled = []
    fake = agent_script(("search_knowledge_base", {"query": "q"}))
    original = fake.converse

    def converse(**kwargs):
        cancelled.append(True)  # the browser leaves while the model is thinking
        return original(**kwargs)

    fake.converse = converse
    with turn.cancellable(lambda: bool(cancelled)), pytest.raises(turn.TurnCancelled):
        pipeline.run_chat("q")
    assert kb["queries"] == []


# --- incidents ------------------------------------------------------------------------------


@pytest.mark.parametrize("number", ["INC0010002", "inc 10002", "0010002", "10002"])
def test_numbers_however_the_agent_writes_them_reach_the_incident(incidents, agent_script, number):
    agent_script(("get_incident", {"number": number}))
    res = pipeline.run_chat("I N C one zero zero zero two, is it resolved?")
    assert res.incident.number == "INC0010002"
    assert incidents[0][0] == "I N C one zero zero zero two, is it resolved?"


@pytest.mark.parametrize("value, expected", [("INC0010002", "INC0010002"), ("10004", "INC0010004"), ("abc", None), ("12345678", None), ("12", None)])
def test_clean_number(value, expected):
    assert agent.clean_number(value) == expected


def test_a_follow_up_is_given_the_previous_incident(incidents, agent_script):
    fake = agent_script(("get_incident", {"number": "INC0010004"}))
    res = pipeline.run_chat("who is blocking it?", "INC0010004")
    assert "Incident discussed in the previous answer: INC0010004" in fake.text()
    assert res.incident.number == "INC0010004"


def test_an_unknown_number_goes_back_to_the_agent(incidents, agent_script):
    fake = agent_script(
        ("get_incident", {"number": "INC0099999"}),
        ("respond", {"reason": "not_found", "answer": "I couldn't find INC0099999.", "spoken": "I couldn't find that incident."}),
    )
    res = pipeline.run_chat("latest on INC0099999")
    assert fake.results(1) == ["There is no incident INC0099999."]
    assert res.kind == "incident" and res.incident is None and res.grounded is False


def test_identify_with_one_match_reports_on_it(incidents, agent_script):
    agent_script(("find_incidents", {"purpose": "identify", "name": "VPN"}))
    assert pipeline.run_chat("is the VPN issue fixed?").incident.number == "INC0010004"


def test_identify_with_several_matches_lets_the_agent_ask_with_choices(incidents, agent_script):
    fake = agent_script(
        ("find_incidents", {"purpose": "identify", "name": "payments"}),
        (
            "respond",
            {
                "reason": "clarify",
                "answer": "Two incidents match. Which one?",
                "spoken": "Two payments incidents match. Which one do you mean?",
                "choices": ["INC0010002", "INC0010007", "INC0010999"],
            },
        ),
    )
    with personalize.use(Address("Shivam")):
        res = pipeline.run_chat("what's happening with payments?")
    shown = fake.results(1)[0]
    assert "INC0010002" in shown and "INC0010007" in shown and "INC0010004" not in shown
    assert [c.number for c in res.choices] == ["INC0010002", "INC0010007"]  # unknown ones dropped
    assert res.choices[0].group == "Payments-L2"
    assert res.kind == "incident" and res.incident is None
    assert res.spoken.endswith("Which one do you mean, Shivam?")
    assert "Shivam" not in res.answer


def test_identify_with_several_matches_can_pick_from_the_conversation(incidents, agent_script):
    agent_script(
        ("find_incidents", {"purpose": "identify", "name": "payments"}),
        ("get_incident", {"number": "INC0010007"}),
    )
    assert pipeline.run_chat("the payments report one").incident.number == "INC0010007"


def test_identify_with_no_match_says_what_was_looked_for(incidents, agent_script):
    fake = agent_script(
        ("find_incidents", {"purpose": "identify", "name": "coffee machine"}),
        ("respond", {"reason": "not_found", "answer": "No such incident.", "spoken": "No such incident."}),
    )
    pipeline.run_chat("is the coffee machine incident fixed?")
    assert fake.results(1)[0].startswith('No incidents matching "coffee machine"')


def test_list_active_p1s(incidents, agent_script):
    agent_script(("list_active_p1s", {}))
    res = pipeline.run_chat("anything burning?")
    assert [c.number for c in res.choices] == ["INC0010002", "INC0010004"]


def test_respond_marks_its_reply_as_not_grounded_and_can_keep_the_incident(incidents, agent_script):
    agent_script(
        ("find_incidents", {"purpose": "act", "name": "VPN"}),
        ("respond", {"reason": "other", "answer": "Which field?", "spoken": "Which field?", "incident_number": "INC0010004"}),
    )
    res = pipeline.run_chat("change the VPN one")
    assert res.grounded is False and res.incident.number == "INC0010004"


def test_the_early_search_is_dropped_when_an_incident_answers(incidents, monkeypatch, agent_script, speculation):
    started = []

    class Early:
        def cancel(self):
            started.append("cancelled")

    monkeypatch.setattr(pipeline, "_speculate", lambda q: Early())
    agent_script(("get_incident", {"number": "INC0010002"}))
    pipeline.run_chat("latest on INC0010002")
    assert started == ["cancelled"]

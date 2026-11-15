import pytest

from botocore.exceptions import ClientError

from app import llm, pipeline
from app.incident_sources import IncidentSourceError
from app.intent import Intent
from app.kb import Chunk
from app.prompts import NOT_FOUND_TEXT
from app.voice_limit import enforce_word_cap, word_count

LONG = " ".join(["word"] * 120) + "."


def test_short_spoken_is_untouched():
    text = "This is a short answer."
    assert enforce_word_cap(text, 50, lambda s, n: pytest.fail("should not be called")) == text


def test_long_spoken_is_rewritten_by_model():
    out = enforce_word_cap(LONG, 50, lambda s, n: "A complete short answer.")
    assert out == "A complete short answer."


def test_long_spoken_falls_back_to_sentence_cut_when_rewrite_too_long():
    long_two_sentences = "First sentence is here. " + LONG
    out = enforce_word_cap(long_two_sentences, 50, lambda s, n: long_two_sentences)
    assert out == "First sentence is here."
    assert word_count(out) <= 50


def test_single_overlong_sentence_is_cut_to_limit():
    out = enforce_word_cap(LONG, 50, lambda s, n: LONG)
    assert word_count(out) <= 50
    assert out.endswith(".")


def test_rewrite_failure_still_respects_cap():
    def boom(s, n):
        raise RuntimeError("bedrock down")

    assert word_count(enforce_word_cap(LONG, 50, boom)) <= 50


def test_no_relevant_chunks_skips_llm(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    monkeypatch.setattr(pipeline.llm, "answer", lambda *a: pytest.fail("LLM must not be called"))
    res = pipeline.run_chat("Who won the 2018 World Cup?")
    assert res.grounded is False
    assert res.answer == NOT_FOUND_TEXT
    assert res.sources == []


def test_model_says_not_found(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [Chunk("text", 0.9, "s3://b/a.pdf")])
    monkeypatch.setattr(pipeline.llm, "answer", lambda q, c: llm.LlmAnswer(False, "", ""))
    assert pipeline.run_chat("q").grounded is False


def test_grounded_answer_enforces_cap_and_returns_sources(monkeypatch):
    chunks = [Chunk("a", 0.9, "s3://b/a.pdf"), Chunk("b", 0.8, "s3://b/a.pdf")]
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: chunks)
    monkeypatch.setattr(
        pipeline.llm, "answer", lambda q, c: llm.LlmAnswer(True, "Long detailed answer.", LONG)
    )
    monkeypatch.setattr(pipeline.llm, "shorten", lambda s, n: "Short and complete.")
    res = pipeline.run_chat("q")
    assert res.grounded is True
    assert res.answer == "Long detailed answer."
    assert res.spoken == "Short and complete."
    assert [s.name for s in res.sources] == ["a.pdf"]


def test_llm_answer_parses_tool_use(monkeypatch):
    class FakeClient:
        def converse(self, **kwargs):
            assert kwargs["toolConfig"]["toolChoice"] == {"tool": {"name": "submit_answer"}}
            # Claude 5 models reject `temperature`, so it must not be sent.
            assert "temperature" not in kwargs["inferenceConfig"]
            return {
                "output": {
                    "message": {
                        "content": [
                            {
                                "toolUse": {
                                    "name": "submit_answer",
                                    "input": {"found": True, "answer": "A", "spoken": "S"},
                                }
                            }
                        ]
                    }
                }
            }

    monkeypatch.setattr(llm, "_client", lambda: FakeClient())
    res = llm.answer("q", [Chunk("t", 0.9, "s3://b/a.pdf")])
    assert (res.found, res.answer, res.spoken) == (True, "A", "S")


def test_llm_answer_without_tool_call_is_not_found(monkeypatch):
    class FakeClient:
        def converse(self, **kwargs):
            return {"output": {"message": {"content": [{"text": "free text"}]}}}

    monkeypatch.setattr(llm, "_client", lambda: FakeClient())
    assert llm.answer("q", [Chunk("t", 0.9, "")]).found is False


def test_llm_shorten_sends_no_temperature(monkeypatch):
    class FakeClient:
        def converse(self, **kwargs):
            # Claude 5 models reject `temperature`, so it must not be sent.
            assert "temperature" not in kwargs["inferenceConfig"]
            return {"output": {"message": {"content": [{"text": " Short answer. "}]}}}

    monkeypatch.setattr(llm, "_client", lambda: FakeClient())
    assert llm.shorten("A much longer spoken answer.", 50) == "Short answer."


# --- incident support ---------------------------------------------------------------

INCIDENT = {
    "number": "INC0010003",
    "sys_id": "9c1b",
    "short_description": "Order sync failing",
    "state": "3",
    "hold_reason": "4",
    "priority": "1",
    "assignment_group": {"value": "g", "display_value": "Integration-Support"},
    "sys_updated_on": "2026-10-26 14:40:00",
}
NOTES = [{"value": "Waiting on architect", "sys_created_on": "2026-10-26 14:40:00"}]


class FakeSource:
    def __init__(self, incidents=None, p1s=None, recent=None):
        self.incidents = incidents if incidents is not None else {"INC0010003": INCIDENT}
        self.p1s = p1s or []
        self.recent = recent  # None: all incidents; an Exception: raised on lookup

    def get_incident(self, number):
        return self.incidents.get(number)

    def get_work_notes(self, sys_id, limit):
        return NOTES

    def get_active_p1s(self):
        return self.p1s

    def get_recent_incidents(self, days=7):
        if isinstance(self.recent, Exception):
            raise self.recent
        return self.recent if self.recent is not None else list(self.incidents.values())


@pytest.fixture(autouse=True)
def _never_reach_aws(monkeypatch):
    monkeypatch.setattr(pipeline, "get_source", lambda: FakeSource())
    # Existing tests exercise the keyword routing used when the intent model is unavailable.
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, ctx=None: None)


def _intent(monkeypatch, **fields):
    seen = {}

    def fake(question, previous):
        seen["args"] = (question, previous)
        return Intent(**fields)

    monkeypatch.setattr(pipeline, "classify_intent", fake)
    return seen


@pytest.fixture
def incident_env(monkeypatch):
    """Incident source and model faked; the KB path fails the test if it is reached."""
    seen = {}

    def fake_answer(question, text):
        seen["question"], seen["text"] = question, text
        return llm.IncidentAnswer(
            "Waiting on the architect.", "It is on hold.", ["Integration-Support"], ["Architect"]
        )

    def use(source):
        monkeypatch.setattr(pipeline, "get_source", lambda: source)

    monkeypatch.setattr(pipeline.llm, "incident_answer", fake_answer)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: pytest.fail("KB must not be called"))
    use(FakeSource())
    seen["use"] = use
    return seen


@pytest.mark.parametrize(
    "question, expected",
    [
        ("What is the latest on INC0010002?", "INC0010002"),
        ("status of inc 0010002 please", "INC0010002"),
        ("INC-0010002", "INC0010002"),
        ("I N C zero zero one zero zero zero three, is it resolved?", "INC0010003"),
        ("tell me about incident number 10004", "INC0010004"),
        ("incident one zero zero zero five", "INC0010005"),
        ("Tell me the latest on incident ABC", None),
        ("incident 12345678", None),
        ("what is speech to text latency?", None),
    ],
)
def test_extract_incident_number(question, expected):
    assert pipeline.extract_incident_number(question) == expected


def test_incident_question_answers_from_live_record(incident_env):
    res = pipeline.run_chat("Which teams are blocking INC0010003?")
    assert res.kind == "incident" and res.grounded is True
    assert res.answer == "Waiting on the architect."
    assert res.spoken == "It is on hold."
    assert res.incident.number == "INC0010003"
    assert (res.incident.state, res.incident.priority) == ("On Hold", "P1 - Critical")
    assert res.incident.group == "Integration-Support"
    assert res.incident.blocking_teams == ["Architect"]
    assert "On hold reason: Awaiting Vendor" in incident_env["text"]
    assert "Waiting on architect" in incident_env["text"]


def test_unknown_incident_number(incident_env):
    res = pipeline.run_chat("latest on INC0099999")
    assert res.kind == "incident" and res.incident is None and res.grounded is False
    assert "INC0099999" in res.answer


def test_follow_up_uses_context_incident(incident_env):
    res = pipeline.run_chat("Is it resolved or still in progress?", "INC0010003")
    assert res.incident.number == "INC0010003"


def test_follow_up_without_context_falls_through_to_kb(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    res = pipeline.run_chat("Is it resolved or still in progress?")
    assert res.kind == "kb" and res.answer == NOT_FOUND_TEXT


def test_unrelated_question_with_context_still_goes_to_kb(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    res = pipeline.run_chat("How does speech recognition work?", "INC0010003")
    assert res.kind == "kb"


def test_no_active_p1s(incident_env):
    incident_env["use"](FakeSource(p1s=[]))
    assert pipeline.run_chat("Are there any P1 incidents right now?").answer == (
        "There are no active P1 incidents right now."
    )


def test_single_active_p1_is_reported_directly(incident_env):
    incident_env["use"](FakeSource(p1s=[INCIDENT]))
    res = pipeline.run_chat("Any P1 incident going on?")
    assert res.incident.number == "INC0010003"


def test_several_active_p1s_asks_which(incident_env):
    other = {**INCIDENT, "number": "INC0010002", "short_description": "Payments errors"}
    incident_env["use"](FakeSource(p1s=[INCIDENT, other]))
    res = pipeline.run_chat("what P1 incidents are active?")
    assert res.kind == "incident" and res.incident is None
    assert "INC0010003" in res.answer and "INC0010002" in res.answer
    assert "2 active P1 incidents" in res.spoken
    assert "INC00" not in res.spoken
    # The titles are spoken, and the same incidents are sent for the voice screen to show.
    assert "Payments errors" in res.spoken
    assert [c.number for c in res.choices] == ["INC0010003", "INC0010002"]
    assert res.choices[1].title == "Payments errors"


def test_answers_that_offer_no_choice_have_none(incident_env):
    incident_env["use"](FakeSource(p1s=[INCIDENT]))
    assert pipeline.run_chat("Any P1 incident going on?").choices == []


def test_model_gives_no_incident_answer(incident_env, monkeypatch):
    monkeypatch.setattr(pipeline.llm, "incident_answer", lambda q, t: None)
    res = pipeline.run_chat("latest on INC0010003")
    assert res.grounded is False and res.incident is None
    assert "INC0010003" in res.answer


def test_long_incident_spoken_answer_is_capped(incident_env, monkeypatch):
    monkeypatch.setattr(
        pipeline.llm, "incident_answer", lambda q, t: llm.IncidentAnswer("A", LONG, [], [])
    )
    monkeypatch.setattr(pipeline.llm, "shorten", lambda s, n: "Short and complete.")
    assert pipeline.run_chat("latest on INC0010003").spoken == "Short and complete."


def test_incident_asked_by_name(incident_env):
    res = pipeline.run_chat("What's the status of the order sync problem?")
    assert res.incident.number == "INC0010003"
    assert "Order sync failing" in incident_env["text"]


def test_strong_name_match_needs_no_incident_word(incident_env):
    res = pipeline.run_chat("What's happening with order sync?")
    assert res.incident.number == "INC0010003"


def test_weak_name_match_without_incident_word_goes_to_kb(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    res = pipeline.run_chat("What's the latest in sync technology?")
    assert res.kind == "kb" and res.answer == NOT_FOUND_TEXT


def test_name_that_matches_nothing_goes_to_kb(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    res = pipeline.run_chat("Is there an issue with speech recognition?")
    assert res.kind == "kb"


def test_name_matching_several_incidents_asks_which(incident_env):
    other = {**INCIDENT, "number": "INC0010009", "short_description": "Order export delayed"}
    incident_env["use"](FakeSource(incidents={"a": INCIDENT, "b": other}))
    res = pipeline.run_chat("What's the status of the order problem?")
    assert res.kind == "incident" and res.incident is None
    assert "INC0010003" in res.answer and "INC0010009" in res.answer
    assert "Order sync failing; Order export delayed" in res.spoken
    assert "INC00" not in res.spoken


def test_follow_up_beats_name_lookup_when_nothing_is_named(incident_env):
    res = pipeline.run_chat("Is it resolved?", "INC0010003")
    assert res.incident.number == "INC0010003"


def test_failed_name_lookup_does_not_break_kb_questions(incident_env, monkeypatch):
    incident_env["use"](FakeSource(recent=IncidentSourceError("down", 503)))
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    assert pipeline.run_chat("What's the latest in sync technology?").kind == "kb"


def test_failed_name_lookup_is_reported_when_question_names_an_incident(incident_env):
    incident_env["use"](FakeSource(recent=IncidentSourceError("down", 503)))
    with pytest.raises(IncidentSourceError):
        pipeline.run_chat("What's the status of the order sync incident?")


# --- routing by the intent model ----------------------------------------------------


def test_intent_incident_by_name(incident_env, monkeypatch):
    seen = _intent(monkeypatch, kind="incident", incident_name="order sync")
    res = pipeline.run_chat("how's that order thing going?", "INC0010002")
    assert res.incident.number == "INC0010003"
    assert seen["args"] == ("how's that order thing going?", "INC0010002")  # sees prior incident
    assert incident_env["question"] == "how's that order thing going?"


def test_intent_name_matches_even_without_cue_words(incident_env, monkeypatch):
    # The keyword rules would ignore this question; the model recognises it.
    _intent(monkeypatch, kind="incident", incident_name="warehouse order sync")
    assert pipeline.run_chat("any word on the warehouse order sync?").incident.number == "INC0010003"


def test_intent_knowledge_goes_to_kb_even_with_incident_words(monkeypatch):
    _intent(monkeypatch, kind="knowledge")
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    res = pipeline.run_chat("What is an outage in voice AI?")  # rules would list the P1s
    assert res.kind == "kb" and res.answer == NOT_FOUND_TEXT


def test_intent_p1_list(incident_env, monkeypatch):
    incident_env["use"](FakeSource(p1s=[]))
    _intent(monkeypatch, kind="p1_list")
    assert pipeline.run_chat("anything burning?").answer == "There are no active P1 incidents right now."


def test_intent_follow_up_uses_previous_incident(incident_env, monkeypatch):
    _intent(monkeypatch, kind="incident", about_previous=True)
    res = pipeline.run_chat("so who is holding it up?", "INC0010003")
    assert res.incident.number == "INC0010003"


def test_intent_number_the_regex_missed(incident_env, monkeypatch):
    _intent(monkeypatch, kind="incident", incident_number="INC0010003")
    assert pipeline.run_chat("the ticket ending in three").incident.number == "INC0010003"


def test_intent_name_with_no_match_says_so_instead_of_asking_kb(incident_env, monkeypatch):
    _intent(monkeypatch, kind="incident", incident_name="coffee machine")
    res = pipeline.run_chat("is the coffee machine incident fixed?")
    assert res.kind == "incident" and res.incident is None
    assert '"coffee machine"' in res.answer


def test_intent_incident_without_any_identifier_lists_p1s(incident_env, monkeypatch):
    incident_env["use"](FakeSource(p1s=[INCIDENT]))
    _intent(monkeypatch, kind="incident")
    assert pipeline.run_chat("what's the latest on the incident?").incident.number == "INC0010003"


def test_number_in_question_skips_the_intent_model(incident_env, monkeypatch):
    monkeypatch.setattr(
        pipeline, "classify_intent", lambda q, c=None: pytest.fail("model must not be called")
    )
    assert pipeline.run_chat("latest on INC0010003").incident.number == "INC0010003"


def test_intent_model_failure_falls_back_to_keyword_routing(incident_env, monkeypatch):
    def boom(question, previous):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Converse")

    monkeypatch.setattr(pipeline, "classify_intent", boom)
    assert pipeline.run_chat("status of the order sync problem?").incident.number == "INC0010003"


def test_unusable_intent_answer_falls_back_to_keyword_routing(incident_env, monkeypatch):
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, c=None: None)
    assert pipeline.run_chat("status of the order sync problem?").incident.number == "INC0010003"


def test_incident_source_error_from_intent_route_is_raised(incident_env, monkeypatch):
    incident_env["use"](FakeSource(recent=IncidentSourceError("down", 503)))
    _intent(monkeypatch, kind="incident", incident_name="order sync")
    with pytest.raises(IncidentSourceError):
        pipeline.run_chat("order sync status")


def test_llm_incident_answer_parses_tool_use(monkeypatch):
    class FakeClient:
        def converse(self, **kwargs):
            assert kwargs["toolConfig"]["toolChoice"] == {"tool": {"name": "submit_incident_update"}}
            assert "<incident>\nrecord text\n</incident>" in kwargs["messages"][0]["content"][0]["text"]
            assert "temperature" not in kwargs["inferenceConfig"]
            tool_input = {
                "answer": " A ",
                "spoken": "S",
                "teams_involved": ["Network-Ops", " "],
                "blocking_teams": "not a list",
            }
            block = {"toolUse": {"name": "submit_incident_update", "input": tool_input}}
            return {"output": {"message": {"content": [block]}}}

    monkeypatch.setattr(llm, "_client", lambda: FakeClient())
    res = llm.incident_answer("q", "record text")
    assert (res.answer, res.spoken) == ("A", "S")
    assert res.teams_involved == ["Network-Ops"] and res.blocking_teams == []


def test_llm_incident_answer_without_tool_call_is_none(monkeypatch):
    class FakeClient:
        def converse(self, **kwargs):
            return {"output": {"message": {"content": [{"text": "free text"}]}}}

    monkeypatch.setattr(llm, "_client", lambda: FakeClient())
    assert llm.incident_answer("q", "record") is None


@pytest.mark.parametrize(
    "question",
    [
        "How much time it will take to complete?",
        "How long will it take?",
        "When will it be fixed?",
        "how soon can we expect it",
    ],
)
def test_timing_follow_up_uses_context_incident_by_keywords(incident_env, monkeypatch, question):
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, c=None: None)
    assert pipeline.run_chat(question, "INC0010003").incident.number == "INC0010003"


def test_general_timing_question_is_not_taken_for_the_incident(monkeypatch):
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, c=None: None)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    assert pipeline.run_chat("How long does text to speech take?", "INC0010003").kind == "kb"


def test_about_previous_wins_even_when_the_model_says_knowledge(incident_env, monkeypatch):
    _intent(monkeypatch, kind="knowledge", about_previous=True)
    res = pipeline.run_chat("How much time will it take to complete?", "INC0010003")
    assert res.incident.number == "INC0010003"

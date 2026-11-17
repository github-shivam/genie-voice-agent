import pytest

from botocore.exceptions import ClientError

from app import llm, pipeline
from app.incident_sources import IncidentSourceError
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


# --- answering from the knowledge base ----------------------------------------------------


def test_no_relevant_chunks_skips_llm(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    monkeypatch.setattr(pipeline.llm, "answer", lambda *a: pytest.fail("LLM must not be called"))
    res = pipeline.answer_from_kb("Who won the 2018 World Cup?")
    assert res.grounded is False
    assert res.answer == NOT_FOUND_TEXT
    assert res.sources == []
    assert pipeline.answer_from_passages("q", []) is None


def test_model_says_not_found(monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [Chunk("text", 0.9, "s3://b/a.pdf")])
    monkeypatch.setattr(pipeline.llm, "answer", lambda q, c: llm.LlmAnswer(False, "", ""))
    assert pipeline.answer_from_kb("q").grounded is False


def test_grounded_answer_enforces_cap_and_returns_sources(monkeypatch):
    chunks = [Chunk("a", 0.9, "s3://b/a.pdf"), Chunk("b", 0.8, "s3://b/a.pdf")]
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: chunks)
    monkeypatch.setattr(
        pipeline.llm, "answer", lambda q, c: llm.LlmAnswer(True, "Long detailed answer.", LONG)
    )
    monkeypatch.setattr(pipeline.llm, "shorten", lambda s, n: "Short and complete.")
    res = pipeline.answer_from_kb("q")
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
        return next((i for i in self.incidents.values() if i["number"] == number), None)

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


def test_incident_question_answers_from_live_record(incident_env, agent_script):
    agent_script(("get_incident", {"number": "INC0010003"}))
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
    assert incident_env["question"] == "Which teams are blocking INC0010003?"


def test_unknown_incident_number_reported_directly(incident_env):
    res = pipeline.run_incident_chat("latest on INC0099999", "INC0099999")
    assert res.kind == "incident" and res.incident is None and res.grounded is False
    assert "INC0099999" in res.answer


def test_no_active_p1s(incident_env, agent_script):
    incident_env["use"](FakeSource(p1s=[]))
    agent_script(("list_active_p1s", {}))
    assert pipeline.run_chat("Are there any P1 incidents right now?").answer == (
        "There are no active P1 incidents right now."
    )


def test_single_active_p1_is_reported_directly(incident_env, agent_script):
    incident_env["use"](FakeSource(p1s=[INCIDENT]))
    agent_script(("list_active_p1s", {}))
    res = pipeline.run_chat("Any P1 incident going on?")
    assert res.incident.number == "INC0010003"
    assert res.choices == []  # an answer that offers no choice has none


def test_several_active_p1s_asks_which(incident_env, agent_script):
    other = {**INCIDENT, "number": "INC0010002", "short_description": "Payments errors"}
    incident_env["use"](FakeSource(p1s=[INCIDENT, other]))
    agent_script(("list_active_p1s", {}))
    res = pipeline.run_chat("what P1 incidents are active?")
    assert res.kind == "incident" and res.incident is None
    assert "INC0010003" in res.answer and "INC0010002" in res.answer
    assert "2 active P1 incidents" in res.spoken
    assert "INC00" not in res.spoken
    # The titles are spoken, and the same incidents are sent for the voice screen to show.
    assert "Payments errors" in res.spoken
    assert [c.number for c in res.choices] == ["INC0010003", "INC0010002"]
    assert res.choices[1].title == "Payments errors"


def test_model_gives_no_incident_answer(incident_env, monkeypatch):
    monkeypatch.setattr(pipeline.llm, "incident_answer", lambda q, t: None)
    res = pipeline.run_incident_chat("latest on INC0010003", "INC0010003")
    assert res.grounded is False and res.incident is None
    assert "INC0010003" in res.answer


def test_long_incident_spoken_answer_is_capped(incident_env, monkeypatch):
    monkeypatch.setattr(
        pipeline.llm, "incident_answer", lambda q, t: llm.IncidentAnswer("A", LONG, [], [])
    )
    monkeypatch.setattr(pipeline.llm, "shorten", lambda s, n: "Short and complete.")
    assert pipeline.run_incident_chat("latest", "INC0010003").spoken == "Short and complete."


def test_incident_source_error_from_a_tool_is_raised(incident_env, agent_script):
    incident_env["use"](FakeSource(recent=IncidentSourceError("down", 503)))
    agent_script(("find_incidents", {"purpose": "identify", "name": "order sync"}))
    with pytest.raises(IncidentSourceError):
        pipeline.run_chat("order sync status")


# --- listing incidents by state, priority, group or subject -------------------------

RESOLVED = {
    "number": "INC0010001",
    "sys_id": "5f0c",
    "short_description": "Customer portal login slow for EU users",
    "state": "6",
    "priority": "2",
    "assignment_group": {"value": "p", "display_value": "Platform-Engineering"},
    "sys_updated_on": "2026-10-25 10:00:00",
}
CLOSED = {
    **RESOLVED,
    "number": "INC0010007",
    "short_description": "Payments report export timed out",
    "state": "7",
    "priority": "3",
    "assignment_group": {"value": "n", "display_value": "Network-Ops"},
}


def _by_number(*incidents):
    return {i["number"]: i for i in incidents}


def _show(**filters):
    return ("find_incidents", {"purpose": "show", **filters})


def test_list_resolved_with_one_match_reports_it(incident_env, agent_script):
    incident_env["use"](FakeSource(incidents=_by_number(INCIDENT, RESOLVED)))
    agent_script(_show(state="resolved"))
    res = pipeline.run_chat("Show me the resolved ticket.", "INC0010003")
    assert res.incident.number == "INC0010001" and res.incident.state == "Resolved"


def test_list_several_matches_asks_which(incident_env, agent_script):
    incident_env["use"](FakeSource(incidents=_by_number(INCIDENT, RESOLVED, CLOSED)))
    agent_script(_show(state="resolved"))
    res = pipeline.run_chat("show resolved tickets")
    assert res.kind == "incident" and res.incident is None
    assert "I found 2 resolved incidents in the last 7 days" in res.answer
    assert "INC0010001" in res.answer and "INC0010007" in res.answer
    assert "INC0010003" not in res.answer  # on hold, not resolved
    assert "(Platform-Engineering, Resolved, P2)" in res.answer
    assert "(Network-Ops, Closed, P3)" in res.answer
    assert [c.number for c in res.choices] == ["INC0010001", "INC0010007"]
    assert "INC00" not in res.spoken and "Customer portal login" in res.spoken


@pytest.mark.parametrize(
    "filters, expected",
    [
        ({"state": "closed"}, "INC0010007"),
        ({"priority": "P2"}, "INC0010001"),
        ({"group": "network ops"}, "INC0010007"),
        ({"state": "open"}, "INC0010003"),
        ({"state": "On Hold"}, "INC0010003"),
        ({"state": "resolved", "name": "payments report"}, "INC0010007"),
    ],
)
def test_list_filters(incident_env, agent_script, filters, expected):
    incident_env["use"](FakeSource(incidents=_by_number(INCIDENT, RESOLVED, CLOSED)))
    agent_script(_show(**filters))
    assert pipeline.run_chat("q").incident.number == expected


def test_list_with_no_filter_lists_everything(incident_env, agent_script):
    incident_env["use"](FakeSource(incidents=_by_number(INCIDENT, RESOLVED, CLOSED)))
    agent_script(_show())
    res = pipeline.run_chat("show all tickets")
    assert len(res.choices) == 3
    assert "(open, or changed in the last 7 days)" in res.answer
    assert "(" not in res.spoken.split(":")[0]


def test_list_with_no_match_says_what_was_looked_for(incident_env, agent_script):
    incident_env["use"](FakeSource(incidents=_by_number(INCIDENT, RESOLVED)))
    agent_script(_show(state="canceled", priority="4"))
    res = pipeline.run_chat("any canceled P4s?")
    assert res.kind == "incident" and res.incident is None and res.choices == []
    assert "canceled P4 incidents in the last 7 days" in res.answer


def test_list_caps_what_is_shown(incident_env, agent_script):
    many = [{**RESOLVED, "number": f"INC00200{i:02d}"} for i in range(15)]
    incident_env["use"](FakeSource(incidents=_by_number(*many)))
    agent_script(_show(state="resolved"))
    res = pipeline.run_chat("list resolved tickets")
    assert len(res.choices) == pipeline.MAX_FILTERED_LISTED
    assert "I found 15 resolved incidents" in res.answer
    assert "Showing the 10 most recently opened." in res.answer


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


def test_agent_failure_on_an_incident_question_answers_from_the_kb(incident_env, monkeypatch, agent_script):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    agent_script(ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Converse"))
    assert pipeline.run_chat("status of the order sync problem?").kind == "kb"

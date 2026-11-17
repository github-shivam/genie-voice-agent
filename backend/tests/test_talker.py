from app import capabilities
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import llm, main, personalize, talker, turn
from app.config import Settings
from app.conversation import conversation as chat_history
from app.prompts import CANNED_ACKS, CHAT_REPLIES
from app.schemas import ChatResponse, HistoryTurn
from app.talker import Talker, TalkerTurn

HISTORY = [
    HistoryTurn(role="user", text="How does speech to text work?"),
    HistoryTurn(role="assistant", text="It turns audio into text."),
]


class FakeClient:
    def __init__(self, tool_input=None, content=None):
        self.tool_input, self.content, self.kwargs = tool_input, content, None

    def converse(self, **kwargs):
        self.kwargs = kwargs
        content = self.content
        if content is None:
            content = [{"toolUse": {"name": "talk", "input": self.tool_input}}]
        return {"output": {"message": {"content": content}}}


def _model(monkeypatch, **kw):
    fake = FakeClient(**kw)
    monkeypatch.setattr(talker, "_client", lambda: fake)
    return fake


# --- the model call -----------------------------------------------------------------------


def test_classify_turn_uses_a_forced_tool_and_no_temperature(monkeypatch):
    fake = _model(monkeypatch, tool_input={"category": "question", "ack": "Sure, checking."})
    turn_ = talker.classify_turn("how does tts work?", "INC0010002")
    assert turn_ == TalkerTurn("question", "Sure, checking.")
    assert fake.kwargs["toolConfig"]["toolChoice"] == {"tool": {"name": "talk"}}
    assert "temperature" not in fake.kwargs["inferenceConfig"]
    text = fake.kwargs["messages"][0]["content"][0]["text"]
    assert "Previous incident discussed: INC0010002" in text and "Message: how does tts work?" in text


def test_classify_turn_sees_the_conversation(monkeypatch):
    fake = _model(monkeypatch, tool_input={"category": "repeat"})
    with chat_history(HISTORY):
        talker.classify_turn("say that again")
    assert "Conversation so far:\nUser: How does speech to text work?" in (
        fake.kwargs["messages"][0]["content"][0]["text"]
    )


@pytest.mark.parametrize(
    "tool_input, content",
    [({"category": "weather"}, None), ({}, None), (None, [{"text": "free text"}])],
)
def test_classify_turn_unusable_answers_return_none(monkeypatch, tool_input, content):
    _model(monkeypatch, tool_input=tool_input, content=content)
    assert talker.classify_turn("q") is None


def test_classify_turn_is_off_without_a_model_id(monkeypatch):
    monkeypatch.setattr(talker, "get_settings", lambda: Settings(_env_file=None, talker_model_id=""))
    monkeypatch.setattr(talker, "_client", lambda: pytest.fail("model must not be called"))
    assert talker.classify_turn("q") is None


# --- what the talker is allowed to say ----------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("  Sure,   let me check. ", "Sure, let me check."),
        ("Okay, checking on the payments issue.", "Okay, checking on the payments issue."),
        ("", ""),
        ("It is resolved already.", "It is resolved already."),  # wording is the prompt's job
        ("Checking INC0010002 for you.", ""),  # digits could be details
        ("Sure, " + "very " * 14 + "slowly.", ""),  # too long
        ("**Sure**, checking.", ""),  # markdown is not speech
        ("line one\n# heading", ""),
    ],
)
def test_clean_ack(text, expected):
    assert talker.clean_ack(text) == expected


def test_canned_ack_is_stable_per_question_and_from_the_list():
    assert talker.canned_ack("how does tts work?") == talker.canned_ack("how does tts work?")
    assert {talker.canned_ack(f"question {i}") for i in range(50)} <= set(CANNED_ACKS)
    assert len({talker.canned_ack(f"question {i}") for i in range(50)}) > 1


def test_small_talk_is_canned_never_model_text():
    guest = personalize.Address(None, hour=10)
    for category in ("greeting", "thanks", "goodbye", "capabilities"):
        res = talker.chat_response(category, guest)
        assert res.answer == res.spoken and res.answer
        assert (res.kind, res.grounded, res.repeat) == ("chat", False, False)
    assert talker.chat_response("thanks", guest).spoken == CHAT_REPLIES["thanks"]
    assert talker.chat_response("capabilities", guest).spoken == capabilities.reply()
    repeat = talker.chat_response("repeat")
    assert repeat.repeat is True and repeat.kind == "chat" and repeat.spoken == ""


# --- the talker for one turn --------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def agent():
    clock = Clock()
    state, events = turn.TurnState(clock), []
    state.finished.set()  # nothing to wait for, so the "still working" loop returns at once
    address = personalize.Address(None, hour=10)  # a guest, in the morning
    return Talker(state, events.append, address=address), state, events, clock


def _classify(monkeypatch, result):
    def fake(question, previous, name=""):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(talker, "classify_turn", fake)


def test_question_gets_the_models_acknowledgement(agent, monkeypatch):
    t, state, events, _ = agent
    _classify(monkeypatch, TalkerTurn("question", "Okay, checking on that."))
    t.run("what is stt?", None)
    assert events == [{"type": "say", "kind": "ack", "text": "Okay, checking on that."}]
    assert state.owner is None  # the worker still answers


@pytest.mark.parametrize(
    "result", [None, RuntimeError("bedrock down"), TalkerTurn("question", "Checking INC0010002.")]
)
def test_unusable_or_failed_model_falls_back_to_a_canned_acknowledgement(agent, monkeypatch, result):
    t, _, events, _ = agent
    _classify(monkeypatch, result)
    t.run("what is stt?", None)
    assert [e["text"] for e in events] == [talker.canned_ack("what is stt?")]


def test_nothing_is_said_once_the_worker_has_the_turn(agent, monkeypatch):
    t, state, events, _ = agent
    state.claim("worker")
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    t.run("q", None)
    assert events == []


def test_a_very_late_acknowledgement_is_dropped(agent, monkeypatch):
    t, state, events, _ = agent
    state.started -= Settings(_env_file=None).talker_ack_max_delay_ms / 1000 + 1
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    t.run("q", None)
    assert events == []


def _talker_settings(monkeypatch, **kw):
    from app import spoken_line

    s = Settings(_env_file=None, **kw)
    monkeypatch.setattr(talker, "get_settings", lambda: s)
    monkeypatch.setattr(spoken_line, "get_settings", lambda: s)
    return s


def test_the_late_limit_comes_from_config(agent, monkeypatch):
    t, state, events, _ = agent
    _talker_settings(monkeypatch, talker_ack_max_delay_ms=500)
    state.started -= 0.6
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    t.run("q", None)
    assert events == []


def _live_agent():
    """A talker on the real clock, for the acknowledgement gate (it waits in real time)."""
    state, events = turn.TurnState(), []
    return Talker(state, events.append, address=personalize.Address(None, hour=10)), state, events


def test_the_acknowledgement_waits_for_the_gate_and_is_said_if_no_answer_came(monkeypatch):
    _talker_settings(monkeypatch, talker_ack_after_ms=150)
    _classify(monkeypatch, TalkerTurn("question", "Sure, checking."))
    t, state, events = _live_agent()
    state.finished.set()  # no "still working" lines
    started = time.monotonic()
    assert t._ack_is_due() is True
    assert time.monotonic() - started >= 0.14


def test_an_answer_that_arrives_before_the_gate_drops_the_acknowledgement(monkeypatch):
    _talker_settings(monkeypatch, talker_ack_after_ms=2000)
    _classify(monkeypatch, TalkerTurn("question", "Sure, checking."))
    t, state, events = _live_agent()
    import threading

    threading.Timer(0.05, lambda: state.claim("worker")).start()
    started = time.monotonic()
    t.run("what is stt?", None)
    assert events == []
    assert time.monotonic() - started < 1  # woken by the answer, not by the gate


def test_with_the_gate_at_zero_the_acknowledgement_does_not_wait(agent, monkeypatch):
    t, _, events, _ = agent
    _talker_settings(monkeypatch, talker_ack_after_ms=0)
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    started = time.monotonic()
    t.run("q", None)
    assert events and time.monotonic() - started < 0.5


def test_adaptive_skips_the_acknowledgement_when_answers_have_been_fast(agent, monkeypatch):
    t, state, events, clock = agent
    _talker_settings(
        monkeypatch,
        talker_ack_after_ms=1000,
        talker_ack_adaptive=True,
        talker_latency_min_samples=3,
    )
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    for ms in (400, 500, 600):
        talker.worker_latency().record(ms)
    clock.now = 1.5  # past the gate already: only the adaptive check can stop it
    t.run("q", None)
    assert events == []


def test_adaptive_still_acknowledges_when_answers_have_been_slow(agent, monkeypatch):
    t, state, events, clock = agent
    _talker_settings(
        monkeypatch,
        talker_ack_after_ms=1000,
        talker_ack_adaptive=True,
        talker_latency_min_samples=3,
    )
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    for ms in (2400, 3000, 3600):
        talker.worker_latency().record(ms)
    clock.now = 1.5
    t.run("q", None)
    assert [e["text"] for e in events] == ["Sure."]


def test_adaptive_needs_enough_samples(agent, monkeypatch):
    t, state, events, clock = agent
    _talker_settings(
        monkeypatch, talker_ack_after_ms=1000, talker_ack_adaptive=True, talker_latency_min_samples=5
    )
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    talker.worker_latency().record(100)
    clock.now = 1.5
    t.run("q", None)
    assert [e["text"] for e in events] == ["Sure."]


def test_worker_latency_percentile_and_window():
    w = talker.WorkerLatency(3)
    assert w.expected(50, 1) is None
    for ms in (100, 900, 200, 300):  # the oldest falls out of the window
        w.record(ms)
    assert w.expected(50, 1) == 300
    assert w.expected(0, 1) == 200 and w.expected(100, 1) == 900
    assert w.expected(50, 4) is None


def test_the_spoken_line_checks_come_from_config(monkeypatch):
    _talker_settings(monkeypatch, spoken_line_max_words=3, spoken_line_forbidden_chars="~")
    assert talker.check_spoken_line("Sure, let me check.") == ""
    assert talker.check_spoken_line("Sure, checking now.") == "Sure, checking now."
    assert talker.check_spoken_line("Sure ~ checking") == ""
    assert talker.check_spoken_line("**Sure**") == "**Sure**"  # markdown is allowed by this config
    assert talker.check_spoken_line("Check three ٣") == ""  # any digit, in any script
    assert talker.check_spoken_line("One two three four", max_words=4) == "One two three four"


@pytest.mark.parametrize("category", ["greeting", "thanks", "goodbye", "capabilities"])
def test_small_talk_is_answered_by_the_talker_and_cancels_the_worker(agent, monkeypatch, category):
    t, state, events, _ = agent
    _classify(monkeypatch, TalkerTurn(category))
    t.run("hello", None)
    assert [e["type"] for e in events] == ["say", "done"]
    expected = talker.chat_response(category, personalize.Address(None, hour=10)).spoken
    assert events[0] == {"type": "say", "kind": "chat", "text": expected}
    assert events[1]["response"]["kind"] == "chat"
    assert state.owner == "talker" and state.cancelled.is_set()
    assert state.claim("worker") is False


def test_small_talk_loses_when_the_worker_answered_first(agent, monkeypatch):
    t, state, events, _ = agent
    state.claim("worker")
    _classify(monkeypatch, TalkerTurn("thanks"))
    t.run("thanks", None)
    assert events == [] and state.owner == "worker"


def test_repeat_replays_without_saying_anything_new(agent, monkeypatch):
    t, _, events, _ = agent
    _classify(monkeypatch, TalkerTurn("repeat"))
    with chat_history(HISTORY):
        t.run("say that again", None)
    assert [e["type"] for e in events] == ["done"]
    assert events[0]["response"]["repeat"] is True


def test_a_reply_to_a_waiting_change_is_left_to_the_worker(agent, monkeypatch):
    t, state, events, _ = agent
    _classify(monkeypatch, TalkerTurn("action_reply", "Okay, one moment."))
    t.run("yes, go ahead", None)
    assert events == [{"type": "say", "kind": "ack", "text": "Okay, one moment."}]
    assert state.owner is None and not state.cancelled.is_set()


@pytest.mark.parametrize("category", ["greeting", "thanks", "goodbye", "capabilities"])
def test_while_a_change_waits_small_talk_is_left_to_the_worker(agent, monkeypatch, category):
    # "Yes, thanks" read as thanks must not cancel the agent that would confirm the change.
    t, state, events, _ = agent
    monkeypatch.setattr(talker.actions, "pending", lambda: object())
    _classify(monkeypatch, TalkerTurn(category))
    t.run("yes, thanks", None)
    assert [e["kind"] for e in events] == ["ack"]
    assert state.owner is None and not state.cancelled.is_set()


def test_while_a_change_waits_repeat_still_replays(agent, monkeypatch):
    t, _, events, _ = agent
    monkeypatch.setattr(talker.actions, "pending", lambda: object())
    _classify(monkeypatch, TalkerTurn("repeat"))
    with chat_history(HISTORY):
        t.run("say that again", None)
    assert events[0]["response"]["repeat"] is True


def test_without_a_waiting_change_the_prompt_does_not_mention_one(monkeypatch):
    fake = _model(monkeypatch, tool_input={"category": "question", "ack": "Sure."})
    talker.classify_turn("yes")
    assert "waiting" not in fake.kwargs["messages"][0]["content"][0]["text"]


def test_repeat_with_nothing_to_repeat_is_treated_as_a_question(agent, monkeypatch):
    t, state, events, _ = agent
    _classify(monkeypatch, TalkerTurn("repeat"))
    t.run("say that again", None)
    assert [e["kind"] for e in events] == ["ack"] and state.owner is None


def test_progress_is_spoken_only_after_a_long_quiet_gap_and_not_too_often(agent):
    t, state, events, clock = agent
    t.progress("searching_kb")  # right at the start: the turn is still quick
    assert events == []
    clock.now = talker.MIN_GAP_SECS + 0.1
    t.progress("drafting")
    clock.now += 1
    t.progress("drafting")  # too soon after the last line
    clock.now += talker.MIN_GAP_SECS
    t.progress("reading_incident")
    clock.now += talker.MIN_GAP_SECS
    t.progress("searching_kb")  # over the cap
    t.progress("unknown_code")
    assert [e["kind"] for e in events] == ["progress", "progress"]
    assert events[0]["text"] == "Got it, putting the answer together."


def test_no_progress_after_the_answer_started(agent):
    t, state, events, clock = agent
    clock.now = 60
    state.claim("worker")
    t.progress("drafting")
    assert events == []


def test_an_abandoned_turn_makes_the_talker_stop_talking(agent, monkeypatch):
    t, state, events, clock = agent
    clock.now = 60
    state.abandon()  # the browser closed the stream
    t.progress("drafting")
    assert t._say("ack", "Sure.") is False
    _classify(monkeypatch, TalkerTurn("greeting"))
    t.run("hello", None)  # does not even call the model
    assert events == [] and state.owner is None


def test_abandoning_wakes_a_talker_that_is_waiting_to_reassure():
    state, events = turn.TurnState(), []
    t = Talker(state, events.append)
    state.abandon()
    started = time.monotonic()
    t._wait_and_reassure()
    assert events == [] and time.monotonic() - started < 1


def test_still_working_lines_follow_the_wait(agent, monkeypatch):
    t, state, events, clock = agent
    state.finished.clear()
    monkeypatch.setattr(talker, "WAITING_AT_SECS", (0.0, 0.0))  # both thresholds already passed
    clock.now = 100
    t._wait_and_reassure()
    assert [(e["kind"], e["text"]) for e in events] == [
        ("waiting", talker.WAITING_LINES[0]),
    ]  # the second is too close to the first
    clock.now = 200  # a long quiet gap later, the first threshold speaks again
    t._wait_and_reassure()
    assert [e["kind"] for e in events] == ["waiting", "waiting"]


def test_the_acknowledgement_deadline_is_read_from_the_turns_clock(agent, monkeypatch):
    t, state, events, clock = agent
    # Only the injected clock says it is late.
    clock.now = Settings(_env_file=None).talker_ack_max_delay_ms / 1000 + 1
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    t.run("q", None)
    assert events == []


def test_the_waiting_thresholds_are_read_from_the_turns_clock(agent):
    t, state, events, clock = agent
    first = talker.WAITING_AT_SECS[0]
    # `finished` is set, so a threshold still ahead returns at once instead of really waiting.
    clock.now = first - 1
    t._wait_and_reassure()
    assert events == []  # not yet due on the turn's clock
    clock.now = first + 0.1  # due on the turn's clock, though no real time has passed
    t._wait_and_reassure()
    assert [(e["kind"], e["text"]) for e in events] == [("waiting", talker.WAITING_LINES[0])]


def test_the_gap_between_lines_and_the_thresholds_share_one_timeline(agent):
    t, state, events, clock = agent
    clock.now = talker.WAITING_AT_SECS[0] + 0.1
    assert t._say("ack", "Sure.")  # just said something
    t._wait_and_reassure()
    assert [e["kind"] for e in events] == ["ack"]  # too close to the line before it
    clock.now += talker.MIN_GAP_SECS
    t._wait_and_reassure()
    assert [e["kind"] for e in events] == ["ack", "waiting"]


def test_still_working_stops_when_the_turn_finishes():
    state, events = turn.TurnState(), []
    t = Talker(state, events.append)
    state.finished.set()
    started = time.monotonic()
    t._wait_and_reassure()
    assert events == [] and time.monotonic() - started < 1


def test_a_talker_failure_never_escapes(agent, monkeypatch):
    t, _, events, _ = agent
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    monkeypatch.setattr(t, "_say", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    t.run("q", None)  # must not raise
    assert events == []


# --- on the stream ------------------------------------------------------------------------


def _lines(res):
    return [json.loads(line) for line in res.text.splitlines()]


def _post(body):
    return TestClient(main.app).post("/api/chat/stream", json=body)


def _slow_worker(monkeypatch, delay=0.3, notify=None):
    """A worker that takes `delay` seconds, then speaks and answers."""

    def fake(question, context):
        time.sleep(delay)
        for code in notify or []:
            llm.notify("progress", code)
        turn.checkpoint()
        llm._listener.get()("spoken", "The answer.")
        return ChatResponse(answer="The answer.", spoken="The answer.", grounded=True, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)


def test_voice_turn_says_an_acknowledgement_before_the_answer(monkeypatch):
    # The acknowledgement right away, as soon as it is ready (TALKER_ACK_AFTER_MS=0).
    monkeypatch.setattr(talker, "get_settings", lambda: Settings(_env_file=None, talker_ack_after_ms=0))
    _classify(monkeypatch, TalkerTurn("question", "Sure, checking."))
    _slow_worker(monkeypatch)
    events = _lines(_post({"message": "what is stt?", "voice": True}))
    assert [e["type"] for e in events] == ["say", "spoken", "done"]
    assert events[0] == {"type": "say", "kind": "ack", "text": "Sure, checking."}


def test_a_late_acknowledgement_never_follows_the_answer(monkeypatch):
    def slow_classify(question, previous, name=""):
        time.sleep(0.3)
        return TalkerTurn("question", "Sure, checking.")

    monkeypatch.setattr(talker, "classify_turn", slow_classify)
    _slow_worker(monkeypatch, delay=0)
    events = _lines(_post({"message": "what is stt?", "voice": True}))
    assert [e["type"] for e in events] == ["spoken", "done"]


def test_small_talk_is_handled_by_the_talker_alone(monkeypatch):
    _classify(monkeypatch, TalkerTurn("thanks"))
    _slow_worker(monkeypatch)
    events = _lines(_post({"message": "thanks!", "voice": True}))
    assert [e["type"] for e in events] == ["say", "done"]
    assert events[1]["response"]["kind"] == "chat"
    assert events[1]["response"]["answer"] == CHAT_REPLIES["thanks"]


def test_the_worker_is_stopped_at_its_next_checkpoint_after_small_talk(monkeypatch):
    _classify(monkeypatch, TalkerTurn("thanks"))
    reached = []

    def worker(question, context):
        time.sleep(0.3)
        turn.checkpoint()
        reached.append("after checkpoint")  # must not happen
        return ChatResponse(answer="x", spoken="x", grounded=False, sources=[])

    monkeypatch.setattr(main, "run_chat", worker)
    _post({"message": "thanks!", "voice": True})
    assert reached == []


def test_text_requests_never_involve_the_talker(monkeypatch):
    monkeypatch.setattr(talker, "classify_turn", lambda *a: pytest.fail("talker must not run"))
    _slow_worker(monkeypatch, delay=0)
    events = _lines(_post({"message": "what is stt?"}))
    assert [e["type"] for e in events] == ["spoken", "done"]


def test_the_talker_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None, talker_enabled=False))
    monkeypatch.setattr(talker, "classify_turn", lambda *a: pytest.fail("talker must not run"))
    _slow_worker(monkeypatch, delay=0)
    events = _lines(_post({"message": "what is stt?", "voice": True}))
    assert [e["type"] for e in events] == ["spoken", "done"]


def test_a_broken_talker_does_not_affect_the_answer(monkeypatch):
    _classify(monkeypatch, RuntimeError("bedrock down"))
    monkeypatch.setattr(talker, "canned_ack", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    _slow_worker(monkeypatch, delay=0.1)
    events = _lines(_post({"message": "what is stt?", "voice": True}))
    assert [e["type"] for e in events] == ["spoken", "done"]
    assert events[-1]["response"]["answer"] == "The answer."


def test_progress_from_the_worker_is_narrated_on_a_long_wait(monkeypatch):
    # The acknowledgement right away, as soon as it is ready (TALKER_ACK_AFTER_MS=0).
    monkeypatch.setattr(talker, "get_settings", lambda: Settings(_env_file=None, talker_ack_after_ms=0))
    monkeypatch.setattr(talker, "MIN_GAP_SECS", 0.0)
    _classify(monkeypatch, TalkerTurn("question", "Sure."))
    _slow_worker(monkeypatch, notify=["drafting"])
    events = _lines(_post({"message": "what is stt?", "voice": True}))
    assert [(e.get("kind")) for e in events if e["type"] == "say"] == ["ack", "progress"]


def test_worker_errors_still_reach_the_client_with_the_talker_running(monkeypatch):
    from app.incident_sources import IncidentSourceError

    _classify(monkeypatch, TalkerTurn("question", "Sure."))

    def boom(*args):
        time.sleep(0.2)
        raise IncidentSourceError("down", 503)

    monkeypatch.setattr(main, "run_chat", boom)
    events = _lines(_post({"message": "latest on INC0010002", "voice": True}))
    assert events[-1]["type"] == "error" and events[-1]["status"] == 503

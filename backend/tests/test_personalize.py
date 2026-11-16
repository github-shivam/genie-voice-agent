import json
import threading

import pytest
from fastapi.testclient import TestClient

from app import intent, llm, main, personalize, pipeline, talker, turn
from app.kb import Chunk
from app.personalize import Address
from app.prompts import CHAT_REPLIES
from app.schemas import ChatResponse
from app.talker import Talker, TalkerTurn

# --- time of day ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hour, part",
    [(0, "evening"), (4, "evening"), (5, "morning"), (11, "morning"), (12, "afternoon"),
     (16, "afternoon"), (17, "evening"), (23, "evening")],
)  # fmt: skip
def test_part_of_day_boundaries(hour, part):
    assert personalize.part_of_day(hour) == part


def test_without_an_hour_the_servers_clock_is_used():
    assert personalize.part_of_day(None) in {"morning", "afternoon", "evening"}


@pytest.mark.parametrize(
    "hour, text",
    [
        (9, "Good morning, Shivam. What can I help you with?"),
        (14, "Good afternoon, Shivam. What can I help you with?"),
        (20, "Good evening, Shivam. What can I help you with?"),
    ],
)
def test_session_greeting_follows_the_time_and_uses_the_name(hour, text):
    assert personalize.session_greeting(Address("Shivam", hour=hour)) == text


def test_session_greeting_for_a_guest_has_no_name():
    assert personalize.session_greeting(Address(None, hour=9)) == "Good morning. What can I help you with?"
    assert personalize.session_greeting(Address("", hour=9)) == "Good morning. What can I help you with?"


def test_the_session_greeting_uses_the_name_even_right_after_it_was_used():
    # A greeting is where a name belongs, so there is no cooldown for it.
    assert "Shivam" in personalize.session_greeting(Address("Shivam", since_name=0, hour=9))


def test_hello_and_goodbye_replies_are_time_aware():
    a = Address("Shivam", hour=10)
    assert personalize.hello_reply(a).startswith("Good morning, Shivam! Ask me about voice AI")
    assert personalize.goodbye_reply(Address("Shivam", hour=10)) == "Goodbye, Shivam! Have a great day."
    assert personalize.goodbye_reply(Address("Shivam", hour=14)) == "Goodbye, Shivam! Have a great afternoon."
    assert personalize.goodbye_reply(Address(None, hour=19)) == "Goodbye! Have a great evening."


# --- when the name is allowed -------------------------------------------------------------


@pytest.mark.parametrize(
    "moment, needs",
    [("greeting", 0), ("goodbye", 0), ("thanks", 2), ("apology", 3), ("clarify", 3), ("filler", 5)],
)
def test_each_moment_needs_its_own_number_of_turns_since_the_name(moment, needs):
    assert personalize.COOLDOWNS[moment] == needs
    assert Address("Shivam", since_name=needs).take(moment) == "Shivam"
    if needs:
        assert Address("Shivam", since_name=needs - 1).take(moment) == ""


def test_a_guest_never_gets_a_name():
    a = Address(None)
    assert [a.take(m) for m in personalize.COOLDOWNS] == [""] * len(personalize.COOLDOWNS)


def test_the_name_is_used_at_most_once_per_turn():
    a = Address("Shivam")
    assert a.take("greeting") == "Shivam"
    assert a.take("apology") == "" and a.take("greeting") == ""


def test_a_name_that_was_not_said_can_be_given_back():
    a = Address("Shivam")
    assert a.take("filler") == "Shivam"
    a.give_back()
    assert a.take("apology") == "Shivam"


def test_only_one_of_two_racing_lines_gets_the_name():
    for _ in range(20):
        a = Address("Shivam")
        got, barrier = [], threading.Barrier(8)

        def grab():
            barrier.wait()
            got.append(a.take("apology"))

        threads = [threading.Thread(target=grab) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert got.count("Shivam") == 1


@pytest.mark.parametrize(
    "text, name, count",
    [
        ("Hi Shivam, hello shivam", "Shivam", 2),
        ("Shivamkumar is here", "Shivam", 0),
        ("Anne and Ann", "Ann", 1),
        ("Hello, J. R.!", "J. R.", 1),
        ("anything", "", 0),
    ],
)
def test_mentions_counts_whole_words_ignoring_case(text, name, count):
    assert personalize.mentions(text, name) == count


# --- lines built by the pipeline ----------------------------------------------------------


def test_thanks_uses_the_name_only_when_it_has_not_been_used_lately():
    assert personalize.thanks_reply(Address("Shivam", since_name=5)) == (
        "You're welcome, Shivam! Ask me anything else whenever you like."
    )
    assert personalize.thanks_reply(Address("Shivam", since_name=1)) == CHAT_REPLIES["thanks"]
    assert personalize.thanks_reply(Address(None)) == CHAT_REPLIES["thanks"]


def test_apologize_names_every_line_once_when_due():
    with personalize.use(Address("Shivam", since_name=9)):
        assert personalize.apologize("I couldn't find that.", "Not found.") == [
            "Sorry, Shivam. I couldn't find that.",
            "Sorry, Shivam. Not found.",
        ]


def test_apologize_leaves_the_lines_alone_for_guests_and_soon_after_the_name():
    with personalize.use(Address(None)):
        assert personalize.apologize("a", "b") == ["a", "b"]
    with personalize.use(Address("Shivam", since_name=1)):
        assert personalize.apologize("a", "b") == ["a", "b"]
    assert personalize.apologize("a") == ["a"]  # outside any request


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Which one do you mean?", "Which one do you mean, Shivam?"),
        ("Tell me which one.", "Tell me which one, Shivam."),
        ("No punctuation", "No punctuation, Shivam"),
    ],
)
def test_addressed_puts_the_name_before_the_closing_punctuation(text, expected):
    with personalize.use(Address("Shivam", since_name=9)):
        assert personalize.addressed(text, "clarify") == expected


# --- the pipeline -------------------------------------------------------------------------


@pytest.fixture
def named():
    """Run the block as Shivam, who has not been called by name lately."""

    def use(since_name=99, hour=10):
        return personalize.use(Address("Shivam", since_name=since_name, hour=hour))

    return use


def test_not_found_apologises_by_name_in_the_text_and_the_speech(named, monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, c=None: None)
    with named():
        res = pipeline.run_chat("Who won the World Cup?")
    assert res.answer == "Sorry, Shivam. I couldn't find that in the knowledge base."
    assert res.spoken == res.answer


def test_not_found_is_unchanged_right_after_the_name_was_used(named, monkeypatch):
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, c=None: None)
    with named(since_name=1):
        res = pipeline.run_chat("Who won the World Cup?")
    assert res.answer == "I couldn't find that in the knowledge base."


class _Source:
    def __init__(self, incidents):
        self.incidents = incidents

    def get_incident(self, number):
        return None

    def get_active_p1s(self):
        return self.incidents

    def get_recent_incidents(self, days=7):
        return self.incidents

    def get_work_notes(self, sys_id, limit):
        return []


def _inc(number, title):
    return {"number": number, "short_description": title, "state": "2", "priority": "1"}


def test_unknown_incident_apologises_in_both_texts_with_one_name(named, monkeypatch):
    monkeypatch.setattr(pipeline, "get_source", lambda: _Source([]))
    with named():
        res = pipeline.run_chat("latest on INC0099999")
    assert res.answer.startswith("Sorry, Shivam. I couldn't find incident INC0099999")
    assert res.spoken.startswith("Sorry, Shivam. I couldn't find that incident")
    assert (res.answer + res.spoken).count("Shivam") == 2  # once per text, never doubled


def test_the_which_one_question_is_spoken_with_the_name_but_shown_without(named, monkeypatch):
    monkeypatch.setattr(
        pipeline, "get_source", lambda: _Source([_inc("INC0010002", "Payments API"), _inc("INC0010003", "Order sync")])
    )
    monkeypatch.setattr(pipeline, "classify_intent", lambda q, c=None: intent.Intent("p1_list"))
    with named():
        res = pipeline.run_chat("what P1 incidents are active?")
    assert res.spoken.endswith("update on, Shivam?")
    assert "Payments API" in res.spoken and "Order sync" in res.spoken  # read out, not "on screen"
    assert "on screen" not in res.spoken
    assert "Shivam" not in res.answer


class _Bedrock:
    """Records every request the models receive, and answers each tool call."""

    def __init__(self):
        self.requests = []

    def converse(self, **kwargs):
        self.requests.append(kwargs)
        tool = kwargs["toolConfig"]["toolChoice"]["tool"]["name"]
        data = {
            "route_question": {"kind": "knowledge"},
            "submit_answer": {"found": True, "answer": "Detailed.", "spoken": "Short."},
            "submit_incident_update": {"answer": "Detailed.", "spoken": "Short."},
        }[tool]
        return {"output": {"message": {"content": [{"toolUse": {"name": tool, "input": data}}]}}}


def test_the_name_never_reaches_the_models_that_write_answers(named, monkeypatch):
    bedrock = _Bedrock()
    for module in (llm, intent):
        monkeypatch.setattr(module, "_client", lambda: bedrock)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [Chunk("passage", 0.9, "s3://b/a.pdf")])
    with named():
        res = pipeline.run_chat("How does speech to text work?")
    assert res.grounded is True and (res.answer, res.spoken) == ("Detailed.", "Short.")
    assert len(bedrock.requests) == 2  # the routing call and the answer call
    assert "Shivam" not in json.dumps(bedrock.requests)


def test_informational_answers_are_never_addressed_by_name(named, monkeypatch):
    bedrock = _Bedrock()
    for module in (llm, intent):
        monkeypatch.setattr(module, "_client", lambda: bedrock)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [Chunk("passage", 0.9, "s3://b/a.pdf")])
    for _ in range(10):
        with named(since_name=99):
            res = pipeline.run_chat("How does speech to text work?")
        assert "Shivam" not in res.answer + res.spoken


# --- the talker ---------------------------------------------------------------------------


class _Clock:
    now = 0.0

    def __call__(self):
        return self.now


def _talker(address):
    state, events = turn.TurnState(_Clock()), []
    state.finished.set()
    return Talker(state, events.append, address=address), state, events


def _model(monkeypatch, result):
    seen = {}

    def fake(question, previous, name=""):
        seen["name"] = name
        return result

    monkeypatch.setattr(talker, "classify_turn", fake)
    return seen


def test_the_model_is_told_the_name_only_when_the_ack_may_use_it(monkeypatch):
    seen = _model(monkeypatch, TalkerTurn("question", "Sure, checking."))
    _talker(Address("Shivam", since_name=99, hour=10))[0].run("q", None)
    assert seen["name"] == "Shivam"
    _talker(Address("Shivam", since_name=2, hour=10))[0].run("q", None)
    assert seen["name"] == ""
    _talker(Address(None, hour=10))[0].run("q", None)
    assert seen["name"] == ""


def test_an_ack_with_the_name_is_spoken_and_uses_up_the_name_for_the_turn(monkeypatch):
    _model(monkeypatch, TalkerTurn("question", "Okay Shivam, checking on that."))
    address = Address("Shivam", since_name=99, hour=10)
    t, _, events = _talker(address)
    t.run("q", None)
    assert events[0]["text"] == "Okay Shivam, checking on that."
    assert address.take("apology") == ""  # the worker's apology will not repeat the name


def test_an_ack_without_the_name_gives_it_back_for_a_later_line(monkeypatch):
    _model(monkeypatch, TalkerTurn("question", "Sure, checking on that."))
    address = Address("Shivam", since_name=99, hour=10)
    t, _, events = _talker(address)
    t.run("q", None)
    assert events[0]["text"] == "Sure, checking on that."
    assert address.take("apology") == "Shivam"


@pytest.mark.parametrize(
    "ack, since_name",
    [
        ("Okay Shivam, checking.", 1),  # the name copied from the conversation, not allowed now
        ("Shivam, Shivam, checking.", 99),  # twice
    ],
)
def test_an_ack_that_misuses_the_name_is_replaced_by_a_canned_line(monkeypatch, ack, since_name):
    _model(monkeypatch, TalkerTurn("question", ack))
    t, _, events = _talker(Address("Shivam", since_name=since_name, hour=10))
    t.run("what is stt?", None)
    assert "Shivam, Shivam" not in events[0]["text"]
    if since_name == 1:
        assert "Shivam" not in events[0]["text"]
        assert events[0]["text"] == talker.canned_ack("what is stt?")


def test_the_canned_fallback_can_use_the_name_when_it_is_due(monkeypatch):
    _model(monkeypatch, None)
    t, _, events = _talker(Address("Shivam", since_name=99, hour=10))
    t.run("what is stt?", None)
    assert "Shivam" in events[0]["text"]
    assert events[0]["text"] == talker.canned_ack("what is stt?", "Shivam")


@pytest.mark.parametrize(
    "category, since_name, expected",
    [
        ("greeting", 0, "Good morning, Shivam! Ask me about voice AI, or for an update on an incident."),
        ("goodbye", 0, "Goodbye, Shivam! Have a great day."),
        ("thanks", 5, "You're welcome, Shivam! Ask me anything else whenever you like."),
        ("thanks", 1, CHAT_REPLIES["thanks"]),
        ("capabilities", 99, CHAT_REPLIES["capabilities"]),
    ],
)
def test_small_talk_replies_use_the_name_where_it_belongs(monkeypatch, category, since_name, expected):
    _model(monkeypatch, TalkerTurn(category))
    t, _, events = _talker(Address("Shivam", since_name=since_name, hour=10))
    t.run("x", None)
    assert events[0] == {"type": "say", "kind": "chat", "text": expected}
    assert events[1]["response"]["answer"] == expected


def test_the_second_waiting_line_may_thank_the_person_by_name(monkeypatch):
    t, state, events = _talker(Address("Shivam", since_name=99, hour=10))
    state.finished.clear()
    monkeypatch.setattr(talker, "WAITING_AT_SECS", (0.0, 0.0))
    ticks = iter(range(100, 10_000, 10))  # time passes between the two lines
    state.clock = lambda: next(ticks)
    t._wait_and_reassure()
    assert [e["text"] for e in events] == [
        talker.WAITING_LINES[0],
        "This is taking a little longer than usual. Thanks for waiting, Shivam.",
    ]


# --- the routes ---------------------------------------------------------------------------


@pytest.fixture
def client(accounts):
    return TestClient(main.app)


def _sign_up(client, name="Shivam"):
    res = client.post(
        "/api/auth/signup",
        json={"name": name, "username": "shivam", "password": "a-long-password", "confirm_password": "a-long-password"},
    )
    assert res.status_code == 200


def test_greeting_route_for_a_guest_and_a_signed_in_user(client):
    assert client.get("/api/greeting", params={"hour": 9}).json() == {
        "text": "Good morning. What can I help you with?"
    }
    _sign_up(client)
    assert client.get("/api/greeting", params={"hour": 15}).json() == {
        "text": "Good afternoon, Shivam. What can I help you with?"
    }
    assert client.get("/api/greeting", params={"hour": 22}).json()["text"].startswith("Good evening, Shivam")


def test_greeting_without_an_hour_still_greets(client):
    assert client.get("/api/greeting").json()["text"].startswith("Good ")


@pytest.mark.parametrize("hour", ["24", "-1", "noon"])
def test_greeting_rejects_a_bad_hour(client, hour):
    assert client.get("/api/greeting", params={"hour": hour}).status_code == 422


def test_greeting_needs_sign_in_when_it_is_required(client, accounts):
    accounts.auth_required = True
    assert client.get("/api/greeting").status_code == 401


def _capture(monkeypatch):
    seen = {}

    def fake(question, context):
        a = personalize.current()
        seen.update(name=a.name, since=a.since_name, hour=a.hour)
        return ChatResponse(answer="a", spoken="s", grounded=False, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    return seen


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_chat_routes_give_the_pipeline_the_name_the_hour_and_the_cooldown(client, monkeypatch, path):
    seen = _capture(monkeypatch)
    _sign_up(client)
    body = {"message": "hi", "since_name": 4, "local_hour": 21}
    assert client.post(path, json=body).status_code == 200
    assert seen == {"name": "Shivam", "since": 4, "hour": 21}


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_a_guest_has_no_name_in_the_pipeline(client, monkeypatch, path):
    seen = _capture(monkeypatch)
    assert client.post(path, json={"message": "hi", "local_hour": 8}).status_code == 200
    assert seen["name"] == "" and seen["since"] == 99


@pytest.mark.parametrize("body", [{"since_name": -1}, {"since_name": 1000}, {"local_hour": 24}, {"local_hour": -1}])
def test_chat_rejects_out_of_range_personalization_fields(client, body):
    assert client.post("/api/chat", json={"message": "hi", **body}).status_code == 422


def test_a_signed_in_voice_turn_says_a_named_acknowledgement(client, monkeypatch):
    _sign_up(client)
    monkeypatch.setattr(
        talker, "classify_turn", lambda q, p, name="": TalkerTurn("question", f"Okay {name}, checking." if name else "Sure.")
    )

    def worker(question, context):
        import time

        time.sleep(0.2)
        llm._listener.get()("spoken", "The answer.")
        return ChatResponse(answer="x", spoken="The answer.", grounded=True, sources=[])

    monkeypatch.setattr(main, "run_chat", worker)
    res = client.post("/api/chat/stream", json={"message": "what is stt?", "voice": True, "since_name": 99})
    events = [json.loads(line) for line in res.text.splitlines()]
    assert events[0] == {"type": "say", "kind": "ack", "text": "Okay Shivam, checking."}

    res = client.post("/api/chat/stream", json={"message": "what is stt?", "voice": True, "since_name": 1})
    assert json.loads(res.text.splitlines()[0])["text"] == "Sure."


def test_a_named_guest_equivalent_is_not_possible_a_guest_cannot_be_called_by_name(client, monkeypatch):
    monkeypatch.setattr(talker, "classify_turn", lambda q, p, name="": TalkerTurn("greeting"))
    res = client.post("/api/chat/stream", json={"message": "hello", "voice": True, "local_hour": 10})
    events = [json.loads(line) for line in res.text.splitlines()]
    assert events[0]["text"].startswith("Good morning! Ask me about voice AI")

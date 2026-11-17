import asyncio
import json
import logging
import random
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import llm, main, turn
from app.config import Settings
from app.incident_sources import IncidentSourceError
from app.json_stream import scan_object
from app.kb import Chunk
from app.schemas import ChatResponse

# ---- scan_object ------------------------------------------------------------------------


def test_reports_complete_fields_and_the_string_in_progress():
    complete, partial = scan_object('{"found": true, "spoken": "Hello there.", "answer": "Par')
    assert complete == {"found": True, "spoken": "Hello there."}
    assert partial == ("answer", "Par")


def test_nothing_is_complete_until_the_closing_quote_arrives():
    complete, partial = scan_object('{"spoken": "Hello')
    assert complete == {}
    assert partial == ("spoken", "Hello")


def test_partial_boolean_is_not_reported():
    assert scan_object('{"found": tr') == ({}, None)
    assert scan_object('{"found": false,')[0] == {"found": False}


def test_nested_values_and_other_types_are_skipped():
    buf = '{"teams": ["a", "spoken"], "n": 3, "spoken": "x", "meta": {"answer": "no"}, "answer": "y"}'
    assert scan_object(buf) == ({"spoken": "x", "answer": "y"}, None)


def test_incomplete_escapes_are_held_back():
    assert scan_object('{"answer": "a\\')[1] == ("answer", "a")
    assert scan_object('{"answer": "a\\u00')[1] == ("answer", "a")
    assert scan_object('{"answer": "a\\ud83d')[1] == ("answer", "a")
    assert scan_object('{"answer": "a\\\\')[1] == ("answer", "a\\")
    assert scan_object('{"answer": "a\\ud83d\\ude00')[1] == ("answer", "a\U0001f600")


def test_quotes_and_keywords_inside_strings_are_not_structure():
    data = {"answer": 'He said "spoken": true, {not json}', "spoken": "ok", "found": True}
    assert scan_object(json.dumps(data))[0] == data


@pytest.mark.parametrize("seed", range(20))
def test_any_chunking_rebuilds_the_final_text(seed):
    rng = random.Random(seed)
    data = {
        "found": True,
        "spoken": "Costs €5 \U0001f600 “fine”.",
        "answer": 'Line one\nLine "two" \\ back\\slash \U0001f600 é 中文\n- bullet',
    }
    raw = json.dumps(data)
    sent = ""
    pos = 0
    while pos < len(raw):
        pos += rng.randint(1, 7)
        complete, partial = scan_object(raw[:pos])
        text = complete.get("answer")
        if text is None and partial and partial[0] == "answer":
            text = partial[1]
        if text is not None:
            assert text.startswith(sent), "the decoded text must only ever grow"
            sent = text
    assert sent == data["answer"]
    assert scan_object(raw)[0] == data


# ---- llm streaming ----------------------------------------------------------------------


class FakeStream:
    def __init__(self, pieces, stop_reason="tool_use"):
        self.events = [{"messageStart": {"role": "assistant"}}]
        self.events += [
            {"contentBlockDelta": {"delta": {"toolUse": {"input": p}}, "contentBlockIndex": 0}}
            for p in pieces
        ]
        self.events.append({"messageStop": {"stopReason": stop_reason}})
        self.closed = False

    def __iter__(self):
        return iter(self.events)

    def close(self):
        self.closed = True


class FakeStreamingClient:
    def __init__(self, payload: dict, step: int = 5):
        raw = json.dumps(payload)
        self.stream = FakeStream([raw[i : i + step] for i in range(0, len(raw), step)])

    def converse_stream(self, **kwargs):
        assert kwargs["toolConfig"]["toolChoice"]["tool"]["name"]
        # Claude 5 models reject `temperature`, so it must not be sent.
        assert "temperature" not in kwargs["inferenceConfig"]
        return {"stream": self.stream}

    def converse(self, **kwargs):
        raise AssertionError("must stream while listening")


def _run(monkeypatch, payload, call):
    client = FakeStreamingClient(payload)
    monkeypatch.setattr(llm, "_client", lambda: client)
    events = []
    with llm.listening(lambda kind, text: events.append((kind, text))):
        result = call()
    assert client.stream.closed
    return result, events


CHUNKS = [Chunk("t", 0.9, "s3://b/a.pdf")]


def test_answer_streams_spoken_first_then_the_reading_answer(monkeypatch):
    payload = {"found": True, "spoken": "Short spoken answer.", "answer": "Long answer with detail."}
    result, events = _run(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))

    assert result == llm.LlmAnswer(True, "Long answer with detail.", "Short spoken answer.")
    assert events[0] == ("spoken", "Short spoken answer.")
    assert [k for k, _ in events].count("spoken") == 1
    assert "".join(t for k, t in events if k == "answer") == "Long answer with detail."


def test_not_found_answer_streams_nothing(monkeypatch):
    payload = {"found": False, "spoken": "Made up.", "answer": "Made up at length."}
    result, events = _run(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert result.found is False
    assert events == []


def test_spoken_over_the_word_cap_is_left_for_the_pipeline(monkeypatch):
    long_spoken = " ".join(["word"] * 80) + "."
    payload = {"found": True, "spoken": long_spoken, "answer": "Reading answer."}
    result, events = _run(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert result.spoken == long_spoken
    assert [k for k, _ in events] == ["answer"] * len(events)
    assert "".join(t for _, t in events) == "Reading answer."


def test_incident_answer_streams_and_keeps_the_team_lists(monkeypatch):
    payload = {
        "spoken": "It is in progress.",
        "answer": "- In progress",
        "teams_involved": ["Payments-L2"],
        "blocking_teams": [],
    }
    result, events = _run(monkeypatch, payload, lambda: llm.incident_answer("q", "record"))
    assert result.teams_involved == ["Payments-L2"] and result.blocking_teams == []
    assert events[0] == ("spoken", "It is in progress.")
    assert "".join(t for k, t in events if k == "answer") == "- In progress"


def test_incident_answer_without_a_tool_call_is_none_when_streaming(monkeypatch):
    class Silent:
        def converse_stream(self, **kwargs):
            return {"stream": FakeStream([])}

    monkeypatch.setattr(llm, "_client", lambda: Silent())
    with llm.listening(lambda *a: pytest.fail("nothing to report")):
        assert llm.incident_answer("q", "record") is None


def _run_cut_off(monkeypatch, raw, call, stop_reason="max_tokens", sentences=False):
    """Stream `raw` (a JSON object cut off part way) and end with `stop_reason`."""
    client = FakeStreamingClient({})
    client.stream = FakeStream([raw[i : i + 5] for i in range(0, len(raw), 5)], stop_reason)
    monkeypatch.setattr(llm, "_client", lambda: client)
    events = []
    with llm.listening(lambda kind, text: events.append((kind, text)), sentences=sentences):
        result = call()
    return result, events


CUT_OFF = '{"found": true, "spoken": "Say this. Then that.", "answer": "A long answer that was cut'


def test_an_answer_cut_off_at_the_token_limit_keeps_what_was_streamed(monkeypatch):
    result, events = _run_cut_off(monkeypatch, CUT_OFF, lambda: llm.answer("q", CHUNKS))
    assert result == llm.LlmAnswer(True, "A long answer that was cut", "Say this. Then that.")
    assert ("spoken", "Say this. Then that.") in events
    assert "".join(t for k, t in events if k == "answer") == result.answer


CUT_OFF_SENTENCES = (
    '{"found": true, "spoken_sentences": ["Say this.", "Then that."], "answer": "A long answer that was cut'
)


def test_a_cut_off_answer_keeps_the_sentences_already_spoken(monkeypatch):
    result, events = _run_cut_off(
        monkeypatch, CUT_OFF_SENTENCES, lambda: llm.answer("q", CHUNKS), sentences=True
    )
    assert [t for k, t in events if k == "spoken_part"] == ["Say this.", "Then that."]
    assert result.found and result.spoken == "Say this. Then that."
    assert result.answer == "A long answer that was cut"


def test_a_cut_off_not_found_answer_is_still_not_found(monkeypatch):
    raw = '{"found": false, "spoken": "Made up.", "answer": "Made up at'
    result, events = _run_cut_off(monkeypatch, raw, lambda: llm.answer("q", CHUNKS))
    assert result.found is False
    assert events == []


def test_broken_json_for_another_stop_reason_is_not_an_answer(monkeypatch):
    result, _ = _run_cut_off(monkeypatch, CUT_OFF, lambda: llm.answer("q", CHUNKS), "end_turn")
    assert result == llm.LlmAnswer(False, "", "")


def test_a_cut_off_incident_answer_keeps_the_text_and_complete_fields(monkeypatch):
    raw = '{"spoken": "It is in progress.", "answer": "- In progress\\n- Waiting on'
    result, _ = _run_cut_off(monkeypatch, raw, lambda: llm.incident_answer("q", "record"))
    assert result.spoken == "It is in progress."
    assert result.answer == "- In progress\n- Waiting on"
    assert result.teams_involved == [] and result.blocking_teams == []


def test_streaming_is_off_without_a_listener(monkeypatch):
    class Plain:
        def converse(self, **kwargs):
            tool = {"name": "submit_answer", "input": {"found": True, "answer": "A", "spoken": "S"}}
            return {"output": {"message": {"content": [{"toolUse": tool}]}}}

        def converse_stream(self, **kwargs):
            raise AssertionError("must not stream without a listener")

    monkeypatch.setattr(llm, "_client", lambda: Plain())
    assert llm.answer("q", CHUNKS) == llm.LlmAnswer(True, "A", "S")


# ---- /api/chat/stream -------------------------------------------------------------------


def _lines(res):
    return [json.loads(line) for line in res.text.splitlines()]


def test_stream_route_sends_events_then_the_final_response(monkeypatch):
    def fake(question, context):
        listener = llm._listener.get()
        listener("spoken", "Say this.")
        listener("answer", "Read ")
        listener("answer", "this.")
        return ChatResponse(answer="Read this.", spoken="Say this.", grounded=True, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    res = TestClient(main.app).post("/api/chat/stream", json={"message": "hi"})

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/x-ndjson")
    events = _lines(res)
    assert [e["type"] for e in events] == ["spoken", "answer", "answer", "done"]
    assert events[0]["text"] == "Say this."
    assert events[-1]["response"] == {
        "answer": "Read this.",
        "spoken": "Say this.",
        "grounded": True,
        "sources": [],
        "kind": "kb",
        "incident": None,
        "choices": [],
        "suggestions": [],
        "repeat": False,
        "pending_action": None,
    }


def test_stream_route_passes_message_and_incident_context(monkeypatch):
    seen = {}

    def fake(question, context):
        seen["args"] = (question, context)
        return ChatResponse(answer="a", spoken="s", grounded=False, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    res = TestClient(main.app).post(
        "/api/chat/stream", json={"message": " is it resolved? ", "incident_context": "INC0010002"}
    )
    assert _lines(res)[-1]["type"] == "done"
    assert seen["args"] == ("is it resolved?", "INC0010002")


@pytest.mark.parametrize("status, expected", [(None, 503), (429, 503), (404, 502)])
def test_stream_route_reports_failures_as_an_error_event(monkeypatch, status, expected):
    def boom(*args):
        raise IncidentSourceError("secret detail", status)

    monkeypatch.setattr(main, "run_chat", boom)
    res = TestClient(main.app).post("/api/chat/stream", json={"message": "hi"})
    events = _lines(res)
    assert [e["type"] for e in events] == ["error"]
    assert events[0]["status"] == expected
    assert "secret detail" not in events[0]["message"]


def test_stream_route_hides_unexpected_errors(monkeypatch):
    def boom(*args):
        raise RuntimeError("internal")

    monkeypatch.setattr(main, "run_chat", boom)
    events = _lines(TestClient(main.app).post("/api/chat/stream", json={"message": "hi"}))
    assert events == [{"type": "error", "status": 500, "message": "Could not get an answer"}]


def test_stream_route_rejects_invalid_requests():
    res = TestClient(main.app).post("/api/chat/stream", json={"message": ""})
    assert res.status_code == 422


# ---- a turn the browser abandons ----------------------------------------------------------


class CountingStream(FakeStream):
    """A stream that records how many events were actually read from it."""

    def __init__(self, pieces):
        super().__init__(pieces)
        self.read = 0

    def __iter__(self):
        for event in self.events:
            self.read += 1
            yield event


def test_a_cancelled_turn_stops_reading_the_model_stream_and_closes_it(monkeypatch):
    raw = json.dumps({"found": True, "spoken": "Say this.", "answer": "A long answer. " * 40})
    stream = CountingStream([raw[i : i + 5] for i in range(0, len(raw), 5)])
    client = FakeStreamingClient({})
    client.stream = stream
    monkeypatch.setattr(llm, "_client", lambda: client)

    cancelled = threading.Event()

    def listener(kind, text):
        if kind == "spoken":
            cancelled.set()  # the browser gives up right after the speech has been sent

    with llm.listening(listener), turn.cancellable(cancelled.is_set):
        with pytest.raises(turn.TurnCancelled):
            llm.answer("q", CHUNKS)

    assert stream.closed, "the Bedrock stream must be closed so it stops generating"
    assert stream.read < len(stream.events) // 2, "no more events are read once cancelled"


def test_an_uncancelled_turn_reads_the_whole_stream(monkeypatch):
    payload = {"found": True, "spoken": "Say this.", "answer": "A long answer."}
    result, _ = _run(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert result.found
    with turn.cancellable(lambda: False):  # a checkpoint that never fires changes nothing
        result, _ = _run(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert result.answer == "A long answer."


def _scope(spec_version: str, body: bytes) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/chat/stream",
        "raw_path": b"/api/chat/stream",
        "query_string": b"",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_closing_the_stream_early_cancels_the_turn(monkeypatch, caplog, spec_version):
    """A browser that goes away mid-turn (an interruption aborts the fetch) must stop the worker."""
    caplog.set_level(logging.INFO, logger="voice_ai_genie")
    monkeypatch.setattr(main, "DISCONNECT_POLL_SECS", 0.05)
    states = []

    class RecordingState(turn.TurnState):
        def __init__(self):
            super().__init__()
            states.append(self)

    monkeypatch.setattr(main.turn, "TurnState", RecordingState)
    working, exited = threading.Event(), threading.Event()

    def long_running_worker(question, context):
        """Stands in for retrieval and the model: busy until a checkpoint says the turn is over."""
        try:
            working.set()
            for _ in range(500):  # 5 s at most, so a missing cancellation fails instead of hanging
                turn.checkpoint()
                time.sleep(0.01)
            return ChatResponse(answer="late", spoken="late", grounded=False, sources=[])
        finally:
            exited.set()

    monkeypatch.setattr(main, "run_chat", long_running_worker)
    body = json.dumps({"message": "hi"}).encode()

    async def scenario():
        disconnect = asyncio.Event()
        sent = []
        requested = False

        async def receive():
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect.wait()  # like uvicorn, keeps answering "disconnected" afterwards
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        app_task = asyncio.create_task(main.app(_scope(spec_version, body), receive, send))
        assert await asyncio.to_thread(working.wait, 5), "the worker never started"
        assert not states[0].cancelled.is_set(), "nothing has been cancelled while the browser waits"
        disconnect.set()  # the browser closes the connection
        await asyncio.wait_for(app_task, 5)
        return sent

    sent = asyncio.run(scenario())

    assert states[0].cancelled.is_set() and states[0].abandoned.is_set()
    assert exited.wait(5), "the worker thread stops at its next checkpoint"
    assert states[0].finished.is_set()
    assert not any(b"late" in m.get("body", b"") for m in sent), "the abandoned answer is never sent"
    deadline = time.monotonic() + 2
    while "Turn cancelled after" not in caplog.text and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "Turn cancelled after" in caplog.text
    assert "Worker finished" not in caplog.text


def test_a_finished_turn_is_not_marked_cancelled(monkeypatch):
    states = []

    class RecordingState(turn.TurnState):
        def __init__(self):
            super().__init__()
            states.append(self)

    monkeypatch.setattr(main.turn, "TurnState", RecordingState)
    monkeypatch.setattr(
        main, "run_chat", lambda q, c: ChatResponse(answer="a", spoken="s", grounded=False, sources=[])
    )
    res = TestClient(main.app).post("/api/chat/stream", json={"message": "hi"})
    assert _lines(res)[-1]["type"] == "done"
    assert not states[0].cancelled.is_set() and not states[0].abandoned.is_set()


# ---- sentence-by-sentence speech (SPOKEN_SENTENCE_STREAMING) -------------------------------
# The tool writes the spoken answer as a list of sentences (spoken_sentences), and each item is
# spoken as soon as it is finished: nothing has to find where a sentence ends.

SENTENCES = ["First sentence here.", "Second one follows!", "Is this the third?"]
LONG_PAYLOAD = {
    "found": True,
    "spoken_sentences": SENTENCES,
    "answer": "The reading answer in detail.",
}


def _run_sentences(monkeypatch, payload, call, sentences=True):
    client = FakeStreamingClient(payload, step=3)
    seen = {}
    real = client.converse_stream

    def converse_stream(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    client.converse_stream = converse_stream
    monkeypatch.setattr(llm, "_client", lambda: client)
    events = []
    with llm.listening(lambda kind, text: events.append((kind, text)), sentences=sentences):
        result = call()
    assert client.stream.closed
    _run_sentences.request = seen
    return result, events


def _spoken_property(request) -> str:
    props = request["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]["properties"]
    return "spoken_sentences" if "spoken_sentences" in props else "spoken"


def test_each_finished_sentence_is_reported_as_it_is_written(monkeypatch):
    result, events = _run_sentences(monkeypatch, LONG_PAYLOAD, lambda: llm.answer("q", CHUNKS))
    assert _spoken_property(_run_sentences.request) == "spoken_sentences"
    parts = [t for k, t in events if k == "spoken_part"]
    assert parts == SENTENCES
    assert "spoken" not in [k for k, _ in events], "the single spoken event is not sent as well"
    assert "".join(t for k, t in events if k == "answer") == "The reading answer in detail."
    assert result.spoken == " ".join(parts), "the final spoken text is exactly what was spoken"


def test_an_item_is_only_reported_once_it_is_finished():
    """A full stop inside an item (3.5) is just text: only the closing quote ends an item."""
    from app.json_stream import scan_string_arrays

    assert scan_string_arrays('{"spoken_sentences": ["It costs 3.') == {"spoken_sentences": ([], False)}
    assert scan_string_arrays('{"spoken_sentences": ["It costs 3.5 dollars.", "And') == {
        "spoken_sentences": (["It costs 3.5 dollars."], False)
    }
    assert scan_string_arrays('{"spoken_sentences": ["A.", "B \\"q\\"."], "x": "y"}') == {
        "spoken_sentences": (["A.", 'B "q".'], True)
    }


def test_the_array_scanner_reads_only_top_level_string_arrays():
    from app.json_stream import scan_string_arrays

    raw = '{"a": "s", "b": {"c": ["x"]}, "teams": ["Ops", 3, "Net"], "d": true, "e": ["o'
    assert scan_string_arrays(raw) == {"teams": (["Ops", "Net"], True), "e": ([], False)}


def test_the_first_sentence_goes_out_while_the_model_is_still_writing(monkeypatch):
    raw = json.dumps(LONG_PAYLOAD)
    stream = CountingStream([raw[i : i + 3] for i in range(0, len(raw), 3)])
    client = FakeStreamingClient({})
    client.stream = stream
    monkeypatch.setattr(llm, "_client", lambda: client)
    read_at_first_part = []

    def listener(kind, text):
        if kind == "spoken_part" and not read_at_first_part:
            read_at_first_part.append(stream.read)

    with llm.listening(listener, sentences=True):
        llm.answer("q", CHUNKS)
    assert read_at_first_part and read_at_first_part[0] < len(stream.events) // 2


def test_nothing_is_spoken_before_the_answer_is_known_to_be_found(monkeypatch):
    payload = {"found": False, "spoken_sentences": SENTENCES, "answer": "Made up."}
    result, events = _run_sentences(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert result.found is False
    assert events == []


def test_sentences_stop_at_the_word_cap(monkeypatch):
    s = Settings(_env_file=None, voice_max_words=8)
    monkeypatch.setattr(llm, "get_settings", lambda: s)
    payload = {
        "found": True,
        "spoken_sentences": ["One two three four.", "Five six seven.", "Eight nine ten eleven twelve.", "Short."],
        "answer": "A.",
    }
    result, events = _run_sentences(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    parts = [t for k, t in events if k == "spoken_part"]
    # Seven words fit. The next sentence would make twelve, and nothing after it is said, even
    # though the last sentence on its own would still fit.
    assert parts == ["One two three four.", "Five six seven."]
    assert result.spoken == "One two three four. Five six seven."
    assert len(result.spoken.split()) <= 8


def test_a_first_sentence_over_the_cap_falls_back_to_the_normal_path(monkeypatch):
    s = Settings(_env_file=None, voice_max_words=5)
    monkeypatch.setattr(llm, "get_settings", lambda: s)
    payload = {"found": True, "spoken_sentences": ["This first sentence is much too long to say.", "Short one."], "answer": "A."}
    result, events = _run_sentences(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert "spoken_part" not in [k for k, _ in events]
    assert result.spoken == "This first sentence is much too long to say. Short one.", "left whole for the pipeline"


def test_an_item_without_final_punctuation_is_still_a_sentence(monkeypatch):
    payload = {"found": True, "spoken_sentences": ["All good.", "Nothing is blocking it"], "answer": "A."}
    result, events = _run_sentences(monkeypatch, payload, lambda: llm.answer("q", CHUNKS))
    assert [t for k, t in events if k == "spoken_part"] == ["All good.", "Nothing is blocking it"]
    assert result.spoken == "All good. Nothing is blocking it"


def test_without_the_option_the_spoken_text_is_one_event(monkeypatch):
    payload = {"found": True, "spoken": " ".join(SENTENCES), "answer": "The reading answer in detail."}
    result, events = _run_sentences(
        monkeypatch, payload, lambda: llm.answer("q", CHUNKS), sentences=False
    )
    assert _spoken_property(_run_sentences.request) == "spoken"
    assert [k for k, _ in events].count("spoken") == 1
    assert "spoken_part" not in [k for k, _ in events]
    assert result.spoken == " ".join(SENTENCES)


def test_incident_answers_stream_sentences_too(monkeypatch):
    payload = {"spoken_sentences": ["It is in progress.", "Payments L2 has it."], "answer": "- In progress"}
    result, events = _run_sentences(monkeypatch, payload, lambda: llm.incident_answer("q", "record"))
    assert _spoken_property(_run_sentences.request) == "spoken_sentences"
    assert [t for k, t in events if k == "spoken_part"] == [
        "It is in progress.",
        "Payments L2 has it.",
    ]
    assert result.spoken == "It is in progress. Payments L2 has it."


def test_the_prompt_asks_for_a_list_of_sentences_only_when_streaming_them():
    from app import prompts

    assert '"spoken_sentences"' in prompts.answer_system_prompt(25, sentences=True)
    assert '"spoken_sentences"' not in prompts.answer_system_prompt(25)
    assert "found, spoken_sentences, answer" in prompts.answer_system_prompt(25, sentences=True)
    assert "spoken_sentences, answer, teams_involved" in prompts.incident_system_prompt(25, sentences=True)


def test_a_plain_request_never_asks_for_sentences(monkeypatch):
    class Plain:
        def converse(self, **kwargs):
            self.kwargs = kwargs
            data = {"found": True, "spoken": "One. Two.", "answer": "A."}
            return {"output": {"message": {"content": [{"toolUse": {"name": "submit_answer", "input": data}}]}}}

    client = Plain()
    monkeypatch.setattr(llm, "_client", lambda: client)
    assert llm.answer("q", CHUNKS).spoken == "One. Two."
    assert _spoken_property(client.kwargs) == "spoken"


def _settings_with(monkeypatch, **kw):
    s = Settings(_env_file=None, **kw)
    monkeypatch.setattr(main, "get_settings", lambda: s)
    return s


@pytest.mark.parametrize(
    "flag, voice, expected", [(True, True, True), (True, False, False), (False, True, False)]
)
def test_sentence_streaming_is_for_voice_requests_with_the_setting_on(
    monkeypatch, flag, voice, expected
):
    _settings_with(monkeypatch, spoken_sentence_streaming=flag, talker_enabled=False)
    seen = {}

    def fake(question, context):
        seen["sentences"] = llm._sentences.get()
        return ChatResponse(answer="a", spoken="s", grounded=False, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    TestClient(main.app).post("/api/chat/stream", json={"message": "hi", "voice": voice})
    assert seen["sentences"] is expected


def test_the_stream_forwards_spoken_parts_and_done_matches_them(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="voice_ai_genie")
    _settings_with(monkeypatch, spoken_sentence_streaming=True, talker_enabled=False)

    def fake(question, context):
        listener = llm._listener.get()
        listener("spoken_part", "First.")
        listener("spoken_part", "Second.")
        listener("answer", "Read this.")
        return ChatResponse(answer="Read this.", spoken="First. Second.", grounded=True, sources=[])

    monkeypatch.setattr(main, "run_chat", fake)
    res = TestClient(main.app).post("/api/chat/stream", json={"message": "hi", "voice": True})
    events = _lines(res)
    assert [e["type"] for e in events] == ["spoken_part", "spoken_part", "answer", "done"]
    assert events[0] == {"type": "spoken_part", "text": "First."}
    assert events[-1]["response"]["spoken"] == "First. Second."
    assert caplog.text.count("Worker spoke after") == 1, "logged once, for the first part"

import pytest

from app import intent
from app.intent import Intent


class FakeClient:
    def __init__(self, tool_input=None, content=None):
        self.tool_input = tool_input
        self.content = content
        self.kwargs = None

    def converse(self, **kwargs):
        self.kwargs = kwargs
        content = self.content
        if content is None:
            content = [{"toolUse": {"name": "route_question", "input": self.tool_input}}]
        return {"output": {"message": {"content": content}}}


@pytest.fixture
def client(monkeypatch):
    def use(**kw):
        fake = FakeClient(**kw)
        monkeypatch.setattr(intent, "_client", lambda: fake)
        return fake

    return use


def test_uses_the_intent_model_with_a_forced_tool(client):
    fake = client(tool_input={"kind": "knowledge"})
    intent.classify("How does text to speech work?")
    assert fake.kwargs["modelId"] == "us.anthropic.claude-haiku-5-5"
    assert fake.kwargs["toolConfig"]["toolChoice"] == {"tool": {"name": "route_question"}}
    # Claude 5 models reject `temperature`, so it must not be sent.
    assert "temperature" not in fake.kwargs["inferenceConfig"]


def test_previous_incident_is_given_to_the_model(client):
    fake = client(tool_input={"kind": "knowledge"})
    intent.classify("is it resolved?", "INC0010002")
    text = fake.kwargs["messages"][0]["content"][0]["text"]
    assert "Previous incident discussed: INC0010002" in text and "Question: is it resolved?" in text

    intent.classify("hello")
    assert "Previous incident discussed: none" in fake.kwargs["messages"][0]["content"][0]["text"]


def test_parses_incident_by_name(client):
    client(tool_input={"kind": "incident", "incident_name": " payments API ", "about_previous": False})
    assert intent.classify("latest on the payments API outage") == Intent(
        "incident", None, "payments API", False
    )


def test_normalises_the_incident_number(client):
    client(tool_input={"kind": "incident", "incident_number": "INC 10002"})
    assert intent.classify("q").incident_number == "INC0010002"


@pytest.mark.parametrize("bad", ["", None, "abc", "12", "123456789"])
def test_ignores_things_that_are_not_incident_numbers(client, bad):
    client(tool_input={"kind": "incident", "incident_number": bad})
    assert intent.classify("q").incident_number is None


def test_about_previous_needs_a_previous_incident(client):
    client(tool_input={"kind": "incident", "about_previous": True})
    assert intent.classify("is it resolved?").about_previous is False
    assert intent.classify("is it resolved?", "INC0010002").about_previous is True


def test_name_is_capped(client):
    client(tool_input={"kind": "incident", "incident_name": "x" * 500})
    assert len(intent.classify("q").incident_name) == intent.MAX_NAME_CHARS


@pytest.mark.parametrize(
    "tool_input, content",
    [
        ({"kind": "something_else"}, None),
        ({}, None),
        (None, [{"text": "free text"}]),
    ],
)
def test_unusable_answers_return_none(client, tool_input, content):
    client(tool_input=tool_input, content=content)
    assert intent.classify("q") is None


def test_empty_model_id_turns_the_classifier_off(monkeypatch):
    monkeypatch.setattr(
        intent, "get_settings", lambda: type("S", (), {"intent_model_id": ""})()
    )
    monkeypatch.setattr(intent, "_client", lambda: pytest.fail("model must not be called"))
    assert intent.classify("q") is None

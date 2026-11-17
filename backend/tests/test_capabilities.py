"""What Genie can do comes from the tool registry; the talker may write small-talk replies; the
agent's out-of-scope and not-found replies may suggest from the same list."""

import dataclasses

import pytest

from app import actions, agent, capabilities, personalize, pipeline, prompts, spoken_line, talker, turn, users
from app.agent import Final, Tool
from app.config import Settings
from app.prompts import NOT_FOUND_TEXT
from app.schemas import ChatResponse
from app.talker import Talker, TalkerTurn


def _settings(monkeypatch, **kw):
    s = Settings(_env_file=None, **kw)
    for module in (talker, spoken_line, agent):
        monkeypatch.setattr(module, "get_settings", lambda: s)
    return s


EXTRA = Tool(
    "check_weather_at_site",
    "Read the weather at a data centre.",
    {"type": "object", "properties": {}},
    lambda t, data: Final(ChatResponse(answer="x", spoken="x", grounded=False, sources=[])),
    capability="check the weather at a data centre",
)


def test_every_tool_in_the_registry_has_routing_guidance_in_the_agent_prompt():
    text = prompts.agent_system_prompt(25) + prompts.agent_system_prompt(25, capabilities_listed=True)
    missing = [name for name in agent.TOOLS if name not in text]
    assert missing == [], f"add routing guidance to the agent prompt for: {missing}"


def test_the_capabilities_reply_lists_what_the_available_tools_do():
    reply = capabilities.reply()
    for name in ("search_knowledge_base", "get_incident", "list_active_p1s"):
        assert agent.TOOLS[name].capability in reply
    # Not offered to this (signed-out) person, so not promised either.
    assert agent.TOOLS["propose_incident_change"].capability not in reply
    assert reply.startswith("I can ") and reply.endswith(".")


def test_a_new_tool_changes_every_description_with_no_prompt_edit(monkeypatch):
    monkeypatch.setattr(agent, "TOOLS", {**agent.TOOLS, EXTRA.name: EXTRA})
    assert "check the weather at a data centre" in capabilities.reply()
    assert "check_weather_at_site" in capabilities.for_model()
    assert "check the weather" in prompts.talker_system_prompt(capabilities.for_talker(), 30)


def test_only_tools_available_now_are_described(monkeypatch):
    owner = users.User(id=1, username="owner", name="", role=users.OWNER)
    monkeypatch.setattr(actions, "allowed", lambda actor=None: True)
    with actions.acting_as(owner):
        assert agent.TOOLS["propose_incident_change"].capability in capabilities.reply()
    hidden = dataclasses.replace(EXTRA, available=lambda: False)
    monkeypatch.setattr(agent, "TOOLS", {**agent.TOOLS, hidden.name: hidden})
    assert "weather" not in capabilities.for_model()


def test_the_fixed_reply_fits_the_reply_limit_even_with_every_tool_available(monkeypatch):
    """Every capability counts, including the owner-only ones: the fixed reply must still be a line
    the talker's own replies would be allowed to say."""
    every = {name: dataclasses.replace(t, available=lambda: True) for name, t in agent.TOOLS.items()}
    monkeypatch.setattr(agent, "TOOLS", every)
    words = len(capabilities.reply().split())
    assert words <= Settings(_env_file=None).talker_reply_max_words, capabilities.reply()


def test_tools_without_a_capability_are_not_abilities():
    names = {t.name for t in capabilities.available()}
    assert "respond" not in names and "confirm_pending_action" not in names


# --- the talker's own replies ---------------------------------------------------------------


class FakeTalkModel:
    def __init__(self, data):
        self.data, self.kwargs = data, None

    def converse(self, **kwargs):
        self.kwargs = kwargs
        return {"output": {"message": {"content": [{"toolUse": {"name": "talk", "input": self.data}}]}}}


def _talker(address):
    state, events = turn.TurnState(), []
    state.finished.set()
    return Talker(state, events.append, address=address), state, events


def test_without_the_setting_the_prompt_and_tool_are_unchanged(monkeypatch):
    _settings(monkeypatch, talker_replies_enabled=False)
    fake = FakeTalkModel({"category": "greeting", "reply": "Hey there, lovely to hear from you!"})
    monkeypatch.setattr(talker, "_client", lambda: fake)
    assert talker.classify_turn("hello") == TalkerTurn("greeting", "", "")
    assert fake.kwargs["system"] == [{"text": prompts.TALKER_SYSTEM_PROMPT}]
    assert "reply" not in fake.kwargs["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]["properties"]


def test_with_the_setting_the_model_sees_the_registry_and_the_time_of_day(monkeypatch):
    _settings(monkeypatch, talker_replies_enabled=True)
    fake = FakeTalkModel({"category": "capabilities", "reply": "I can look things up for you."})
    monkeypatch.setattr(talker, "_client", lambda: fake)
    with personalize.use(personalize.Address(None, hour=20)):
        got = talker.classify_turn("what can you do?")
    assert got == TalkerTurn("capabilities", "", "I can look things up for you.")
    system = fake.kwargs["system"][0]["text"]
    assert capabilities.for_talker() in system and "It is evening for the user." in system
    assert prompts._TALKER_INTRO not in system
    props = fake.kwargs["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]["properties"]
    assert "reply" in props


@pytest.mark.parametrize(
    ("category", "since_name", "reply", "expected"),
    [
        ("greeting", 0, "Good evening! What's on your mind?", "Good evening! What's on your mind, Shivam?"),
        ("thanks", 0, "Any time, happy to help.", "Any time, happy to help."),  # name not due yet
        ("thanks", 5, "Any time, happy to help.", "Any time, happy to help, Shivam."),
        ("capabilities", 99, "I can look things up in the knowledge base and check on incidents.", None),
    ],
)
def test_a_checked_reply_is_said_and_personalize_adds_the_name(monkeypatch, category, since_name, reply, expected):
    _settings(monkeypatch, talker_replies_enabled=True)
    monkeypatch.setattr(talker, "classify_turn", lambda q, p, name="": TalkerTurn(category, "", reply))
    t, state, events = _talker(personalize.Address("Shivam", since_name=since_name, hour=20))
    t.run("x", None)
    assert events[0]["text"] == (expected or reply)
    assert state.owner == "talker"


@pytest.mark.parametrize(
    "reply",
    [
        "Hello Shivam, good to see you!",  # the model may not use the name
        "Hi! There are 3 active P1s.",  # digits could be facts
        "**Hello** there!",  # not speech
        "Hello " + "there " * 40,  # too long
        "",
    ],
)
def test_an_unusable_reply_falls_back_to_the_fixed_line(monkeypatch, reply):
    _settings(monkeypatch, talker_replies_enabled=True)
    monkeypatch.setattr(talker, "classify_turn", lambda q, p, name="": TalkerTurn("greeting", "", reply))
    address = personalize.Address("Shivam", since_name=0, hour=10)
    t, _, events = _talker(address)
    t.run("hello", None)
    assert events[0]["text"] == "Good morning, Shivam! Ask me about voice AI, or for an update on an incident."


def test_a_reply_is_ignored_when_the_setting_is_off(monkeypatch):
    _settings(monkeypatch, talker_replies_enabled=False)
    fake = FakeTalkModel({"category": "thanks", "reply": "Any time!"})
    monkeypatch.setattr(talker, "_client", lambda: fake)
    t, _, events = _talker(personalize.Address(None, hour=10))
    t.run("thanks", None)
    assert events[0]["text"] == prompts.CHAT_REPLIES["thanks"]


# --- the agent's replies ----------------------------------------------------------------------


def test_the_agent_gets_the_capability_list_only_with_the_setting(monkeypatch, agent_script):
    _settings(monkeypatch, respond_capabilities_enabled=False)
    fake = agent_script(("respond", {"reason": "cannot_do", "answer": "No.", "spoken": "No."}))
    agent.run("who won the world cup?")
    assert "What Genie can do" not in fake.text()
    assert "can only help with voice AI" in fake.requests[0]["system"][0]["text"]

    _settings(monkeypatch, respond_capabilities_enabled=True)
    fake = agent_script(("respond", {"reason": "cannot_do", "answer": "No.", "spoken": "No."}))
    agent.run("who won the world cup?")
    assert f"What Genie can do for this user:\n{capabilities.for_model()}" in fake.text()
    assert "general summary of one or two things Genie can do" in fake.requests[0]["system"][0]["text"]


@pytest.mark.parametrize("listed", [False, True])
def test_respond_never_names_topics_or_mechanics_whatever_the_settings(listed):
    """The hygiene rules hold with or without the capability list, and with the catalog off: the
    agent may offer topics only as ids a tool listed, and never says how Genie works."""
    text = prompts.agent_system_prompt(25, capabilities_listed=listed, line_words=14)
    assert "Never name a topic, question, document or example" in text
    assert "only ids a tool result in this turn listed as verified answerable" in text
    assert "Never describe how Genie works: no searching or how many times, no passages" in text
    assert "at most 14 words" in text
    # The old rule invited the agent to make up a related topic when something was not found.
    assert "suggest a related thing" not in text


def test_an_agent_reply_is_never_grounded_even_with_suggestions(monkeypatch, agent_script):
    _settings(monkeypatch, respond_capabilities_enabled=True)
    agent_script(
        ("respond", {"reason": "not_found", "answer": "Not found. I can check incidents.", "spoken": "Not found."})
    )
    res = agent.run("what is quantum voice?")
    assert res.grounded is False and res.sources == []


def test_with_the_agent_off_not_found_is_still_the_fixed_line(monkeypatch):
    s = Settings(_env_file=None, agent_model_id="", respond_capabilities_enabled=True)
    monkeypatch.setattr(agent, "get_settings", lambda: s)
    monkeypatch.setattr(pipeline.kb, "retrieve", lambda q: [])
    assert agent.run("what is quantum voice?").answer == NOT_FOUND_TEXT

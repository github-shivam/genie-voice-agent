"""What Genie can do, built from the agent's tool registry (agent.TOOLS).

Every description of Genie's abilities, to the person or to a model, comes from here: the talker's
"what can you do?" reply and its fallback, and the list the agent may suggest from when something is
out of scope or not found. Only the tools available to this person right now count (`available()`,
so changing incidents shows up for the owner only), and adding a tool with a `capability` changes
all of them, with no prompt to edit.
"""

from . import agent
from .prompts import CAPABILITIES_REPLY


def available() -> list["agent.Tool"]:
    """The tools this person may use now that say what they let Genie do."""
    return [t for t in agent.TOOLS.values() if t.capability and t.available()]


def for_model() -> str:
    """One line per ability, with its tool's name and description, for a model's context."""
    return "\n".join(f"- {t.capability} ({t.name}: {t.description})" for t in available())


def phrases() -> list[str]:
    return [t.capability for t in available()]


def for_talker() -> str:
    """The abilities alone, in the person's terms, for the talker that says them aloud (the tools'
    descriptions are for the agent, and use codes such as "P1" that are not said as written)."""
    return "\n".join(f"- {p}" for p in phrases())


def join_items(items: list[str]) -> str:
    """"a", "a and b", "a, b, and c"."""
    if len(items) <= 2:
        return " and ".join(items)
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def reply() -> str:
    """The fixed "what can you do?" reply, when no model writes one."""
    return CAPABILITIES_REPLY.format(abilities=join_items(phrases()))

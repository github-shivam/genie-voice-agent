"""Measure whether Genie's suggestions after a not-found reply can really be answered, using the live
agent, knowledge base, answer model and topic catalog. Run from the backend folder:
    python -m scripts.eval_suggestions
    python -m scripts.eval_suggestions --max-calls 150 --out results.json

Each case is a question the knowledge base does not cover (the first two are from a real session in
which Genie made up topics). It goes through the real agent (agent.py) with TOPIC_CATALOG_ENABLED on.
Then:
  - every suggestion returned is asked, as its chip asks it, through the real agent, and must come
    back answered (grounded=True);
  - a model judge reads each not-found reply, with a structured output: does it describe how Genie
    works (searching, how often, passages, tools, the knowledge base's internals)? does the part the
    agent wrote (not the lead-in and labels code adds) name a topic Genie could help with?

Reported: the share of suggestions that are answerable (target 100%), the share of not-found replies
that mention internal mechanics (target 0%), and the share whose own text names a topic (target 0%).
Bedrock calls (agent, retrieval, answer, embedding and judge calls) are counted and held to
--max-calls: a case is only started while the budget can still cover it.
"""

import os

os.environ["TOPIC_CATALOG_ENABLED"] = "true"  # this process only; .env is not read for it or changed

import argparse  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from app import agent, capabilities, conversation, kb, llm, topic_catalog  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.schemas import ChatResponse, HistoryTurn  # noqa: E402
from scripts.build_topic_catalog import Budget  # noqa: E402

CASES = [
    {"q": "I want to know about voice AI call flows."},
    {"q": "Okay, tell me about call design.", "after": 0},
    {"q": "How do I configure a SIP trunk for our contact center?"},
    {"q": "Which microphone should I buy for recording podcasts?"},
    {"q": "How much does a Genesys Cloud licence cost per seat?"},
    {"q": "How do I train a custom wake word for a smart speaker?"},
]
# The most calls one case may take: the agent's steps, searches and answer attempts, the embedding,
# the judge, and each suggestion asked through the agent.
CASE_CALLS = 16

JUDGE_PROMPT = """You review replies from Genie, a voice and chat assistant, to questions it could not answer. A reply has two parts, given separately:
- <own_text>: what the assistant's model wrote itself, written and spoken.
- <added_by_genie>: a sentence Genie's code may add after it, naming topics from a list checked beforehand. Those topics are allowed.

Call the judge_reply tool with:
- "mentions_internals": true if either part describes how the assistant works: that it searched or looked something up, how many times, passages, documents, sources, tools, a knowledge base or what is in it. Saying plainly that it has no information on something is not internals.
- "names_topic": true if <own_text> alone names a specific topic, question, document or example as something the assistant can help with, knows about or could answer (for example "try asking about call design"). Judge only <own_text>: ignore every topic in <added_by_genie>. A general summary of what the assistant does ("I can answer voice AI questions and give incident updates") is not a topic.
- "reason": one short sentence."""

JUDGE_TOOL = {
    "toolSpec": {
        "name": "judge_reply",
        "description": "Judge one not-found reply.",
        "inputSchema": {
            "json": {
                "type": "object",
                "properties": {
                    "mentions_internals": {"type": "boolean"},
                    "names_topic": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["mentions_internals", "names_topic", "reason"],
            }
        },
    }
}


def _ask(question: str, history: list[HistoryTurn] | None = None) -> ChatResponse:
    with conversation.conversation(history or []):
        return agent.run(question)


def added_by_code(question: str, res: ChatResponse) -> str:
    """The lead-in and labels code adds after the reply, or "" without suggestions."""
    if not res.suggestions:
        return ""
    return agent._pick_lead_in(question).format(
        topics=capabilities.join_items([s.label for s in res.suggestions])
    )


def own_text(question: str, res: ChatResponse) -> tuple[str, str]:
    """What the agent wrote, written and spoken, without what code adds after it."""
    added = added_by_code(question, res)
    if not added:
        return res.answer, res.spoken
    return res.answer.removesuffix(added).rstrip(), res.spoken.removesuffix(added).rstrip()


def judge(question: str, res: ChatResponse) -> dict:
    s = get_settings()
    written, spoken = own_text(question, res)
    text = (
        f"Question: {question}\n\n<own_text>\nWritten: {written}\nSpoken: {spoken}\n</own_text>\n\n"
        f"<added_by_genie>\n{added_by_code(question, res) or '(nothing)'}\n</added_by_genie>"
    )
    resp = llm._client().converse(
        modelId=s.bedrock_model_id,
        system=[{"text": JUDGE_PROMPT}],
        messages=[{"role": "user", "content": [{"text": text}]}],
        toolConfig={"tools": [JUDGE_TOOL], "toolChoice": {"tool": {"name": "judge_reply"}}},
        inferenceConfig={"maxTokens": 300},
    )
    for block in resp["output"]["message"]["content"]:
        if "toolUse" in block:
            data = block["toolUse"]["input"]
            return {
                "mentions_internals": bool(data.get("mentions_internals")),
                "names_topic": bool(data.get("names_topic")),
                "reason": str(data.get("reason") or ""),
            }
    raise RuntimeError("the judge called no tool")


def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "0/0 (no cases)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--max-calls", type=int, default=100, help="most Bedrock calls to make")
    parser.add_argument("--out", help="write every result to this JSON file")
    args = parser.parse_args()
    s = get_settings()
    if not (s.kb_id and s.bedrock_model_id and s.agent_model_id):
        print("KB_ID, BEDROCK_MODEL_ID and AGENT_MODEL_ID must be set.")
        return 2

    budget = Budget(args.max_calls)
    for client in {id(c): c for c in (kb._client(), llm._client(), agent._client(), topic_catalog._runtime())}.values():
        budget.watch(client)

    results: list[dict] = []
    for i, case in enumerate(CASES):
        if budget.left() < CASE_CALLS:
            print(f"Budget too low to start case {i + 1} ({case['q']!r}); stopping.")
            break
        history = []
        if "after" in case and case["after"] < len(results):
            before = results[case["after"]]
            history = [
                HistoryTurn(role="user", text=before["q"]),
                HistoryTurn(role="assistant", text=before["answer"], spoken=before["spoken"], detail=True),
            ]
        res = _ask(case["q"], history)
        row = {
            "q": case["q"],
            "answer": res.answer,
            "spoken": res.spoken,
            "grounded": res.grounded,
            "suggestions": [s.model_dump() for s in res.suggestions],
        }
        if res.grounded:
            row["note"] = "answered: the knowledge base covers this, so it is not an out-of-scope case"
        else:
            row["judge"] = judge(case["q"], res)
            row["followed"] = []
            for sug in res.suggestions:
                followed = _ask(sug.question)
                row["followed"].append({"question": sug.question, "grounded": followed.grounded, "answer": followed.answer[:200]})
        results.append(row)

    not_found = [r for r in results if not r["grounded"]]
    followed = [f for r in not_found for f in r["followed"]]
    print(f"{len(results)} cases run, {len(not_found)} not found, {len(followed)} suggestions\n")
    for r in results:
        print(f"Q: {r['q']}")
        print(f"   spoken: {r['spoken']}")
        if "note" in r:
            print(f"   {r['note']}")
            continue
        j = r["judge"]
        print(f"   judge: internals={j['mentions_internals']} names_topic={j['names_topic']} ({j['reason']})")
        for f in r["followed"]:
            print(f"   suggestion {'ANSWERED' if f['grounded'] else 'NOT ANSWERED'}: {f['question']}")
    print()
    print(f"Suggestions answerable          {_pct(sum(f['grounded'] for f in followed), len(followed))}  (target 100%)")
    print(f"Not-found replies with mechanics {_pct(sum(r['judge']['mentions_internals'] for r in not_found), len(not_found))}  (target 0%)")
    print(f"Not-found replies naming topics  {_pct(sum(r['judge']['names_topic'] for r in not_found), len(not_found))}  (target 0%)")
    print(f"Not-found replies with suggestions {_pct(sum(bool(r['suggestions']) for r in not_found), len(not_found))}")
    print(f"Bedrock calls: {budget.used} of {budget.limit}")
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=2), encoding="utf-8")
    ok = all(f["grounded"] for f in followed) and not any(
        r["judge"]["mentions_internals"] or r["judge"]["names_topic"] for r in not_found
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Measure how often the agent sends questions to the right place, using the live agent model.

Run from the backend folder:
    python -m scripts.eval_routing                 # every case in routing_cases.json, 3 runs each
    python -m scripts.eval_routing --runs 1        # one run each
    python -m scripts.eval_routing --out results.json

Each case goes through the real agent (agent.py): the agent model on Bedrock decides which tools to
call, and the real tool code runs against the sample incidents from backend/seed. What would write
the final answer is stubbed: no knowledge-base search, no answer model, no DynamoDB. A case costs
one to AGENT_MAX_STEPS small agent-model calls per run.

Two scores are reported:
  route  the question went to the right source (knowledge base or incident data)
  exact  it reached the right place within that source: the right incident, the P1 list, or
         a list with the right state, priority, group and subject filters
"""

import argparse
import dataclasses
import json
import statistics
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path

from app import agent, conversation, pipeline
from app.agent import Final
from app.config import get_settings
from app.schemas import ChatResponse, HistoryTurn
from app.seed_data import load_seed

CASES_FILE = Path(__file__).with_name("routing_cases.json")
INCIDENT_TOOLS = {"get_incident", "find_incidents", "list_active_p1s"}
# With CONTINUE_ANSWER_ENABLED the agent is offered continue_previous_answer, and the "continue"
# cases are run. A case with "also": "continue" accepts it too ("tell me more").
CONTINUE_ON = get_settings().continue_answer_enabled

HISTORIES = {
    "p1_listing": [
        ("user", "Are there any P1s right now?"),
        (
            "assistant",
            "There are 3 active P1 incidents. Which one do you want an update on?\n\n"
            "- **INC0010002**: Payments API returning 503 errors for card checkout (Payments-L2)\n"
            "- **INC0010004**: Global VPN outage affecting remote employees (Network-Ops)\n"
            "- **INC0010003**: Order sync to warehouse system failing intermittently "
            "(Integration-Support)",
        ),
    ],
    "kb_barge_in": [
        ("user", "What is barge-in?"),
        (
            "assistant",
            "Barge-in lets the caller interrupt the assistant while it is speaking. The assistant "
            "stops talking as soon as it hears the caller and listens to the new request.",
        ),
    ],
    # An answer that ends with the answer model's follow-up offer, as in a real session where
    # "Yes." to it was searched as a new question and came back not found.
    "kb_offer": [
        ("user", "What are the most important tips for a voice AI assistant?"),
        (
            "assistant",
            "For audio quality, use echo cancellation and check your microphone sample rate. "
            "Retrieve only three to six chunks to keep prompts short and responses fast. Record "
            "conversations only with proper notice, consent, encryption, and access controls. "
            "Want the full troubleshooting guide for common problems?",
        ),
    ],
    "kb_stt": [
        ("user", "How does speech to text work?"),
        (
            "assistant",
            "Speech to text turns audio into words. An acoustic model maps the sound to speech "
            "units and a language model picks the most likely words.",
        ),
    ],
}

_calls: ContextVar[list] = ContextVar("eval_calls")


class _Outcome(ChatResponse):
    """Where the agent sent the question, returned by the stubbed destinations."""


def _marker(kind: str, **details) -> _Outcome:
    return _Outcome(answer=json.dumps({"kind": kind, **details}), spoken="", grounded=False, sources=[])


class _SeedSource:
    def __init__(self):
        self.incidents, _ = load_seed()

    def get_incident(self, number):
        return next((i for i in self.incidents if i["number"] == number), None)

    def get_work_notes(self, sys_id, limit):
        return []

    def get_active_p1s(self):
        return [i for i in self.incidents if i.get("priority") == "1" and i.get("state") in ("1", "2", "3")]

    def get_recent_incidents(self, days: int = 7):
        return self.incidents


def _recorded(tool: agent.Tool) -> agent.Tool:
    def run(t, data):
        _calls.get().append((tool.name, data))
        return tool.run(t, data)

    return dataclasses.replace(tool, run=run)


def _install_stubs() -> None:
    source = _SeedSource()
    pipeline.get_source = lambda: source
    pipeline.report_on_incident = lambda question, incident: _marker("incident", number=incident["number"])
    pipeline.run_incident_chat = lambda question, number: _marker("incident", number=number)
    pipeline.run_active_p1_chat = lambda question: _marker("p1_list")
    pipeline.run_incident_list_chat = lambda question, state="", priority="", group="", subject="": (
        _marker("list", state=state, priority=priority, group=group, subject=subject)
    )
    # The agent model failing falls back to the knowledge base.
    pipeline.answer_from_kb = lambda question, speculative=None: _marker("kb", fallback=True)
    pipeline._speculate = lambda question: None
    tools = dict(agent.TOOLS)
    tools["search_knowledge_base"] = dataclasses.replace(
        tools["search_knowledge_base"],
        run=lambda t, data: Final(_marker("kb", query=str(data.get("query") or ""))),
    )
    # Going on with the last answer: offered (as if one were stored) when the setting is on.
    tools["continue_previous_answer"] = dataclasses.replace(
        tools["continue_previous_answer"],
        run=lambda t, data: Final(_marker("continue")),
        available=lambda: CONTINUE_ON,
    )
    agent.TOOLS = {name: _recorded(tool) for name, tool in tools.items()}


def _decide(case: dict) -> dict:
    """Ask one case and describe where it went."""
    calls: list = []
    _calls.set(calls)
    turns = [HistoryTurn(role=r, text=t) for r, t in HISTORIES.get(case.get("history"), [])]
    with conversation.conversation(turns):
        res = agent.run(case["q"], case.get("prev"))
    via = " > ".join(name for name, _ in calls) or "fallback"
    incident_source = any(name in INCIDENT_TOOLS for name, _ in calls)
    if isinstance(res, _Outcome):
        got = json.loads(res.answer)
    else:  # the agent replied itself
        got = {"kind": "respond", "said": res.answer[:160], "choices": [c.number for c in res.choices]}
    return {**got, "via": via, "incident_source": incident_source or got["kind"] not in ("kb", "respond")}


def _squash(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


def _accepts(expected, value: str) -> bool:
    options = expected if isinstance(expected, list) else [expected]
    return value in options


def _route_ok(case: dict, got: dict) -> bool:
    if got["kind"] == "continue" and case.get("also") == "continue":
        return True
    if case["expect"] == "continue":
        return got["kind"] == "continue"
    if case["expect"] == "kb":
        return got["kind"] == "kb"
    if case["expect"] == "kb_or_respond":
        return not got["incident_source"]
    return got["incident_source"]


def _exact(case: dict, got: dict) -> bool:
    expect = case["expect"]
    kind = got["kind"]
    if kind == "continue" and case.get("also") == "continue":
        return True
    if expect == "continue":
        return kind == "continue"
    if expect == "kb":
        return kind == "kb"
    if expect == "kb_or_respond":
        return kind in ("kb", "respond") and not got["incident_source"]
    if expect == "incident":
        return kind == "incident" and got["number"] == case["number"]
    if expect == "p1_list":
        # A list of open (or all) P1s, or of all open incidents, answers these too.
        return kind == "p1_list" or (
            kind == "list"
            and got["state"] in ("open", "")
            and got["priority"] in ("1", "")
            and not got["group"]
            and not got["subject"]
        )
    if expect == "list":
        return (
            kind == "list"
            and _accepts(case.get("state", ""), got["state"])
            and _accepts(case.get("priority", ""), got["priority"])
            and (
                _squash(case["group_name"]) in _squash(got["group"])
                if "group_name" in case
                else not got["group"]
            )
            and (
                _squash(case["subject"]) in _squash(got["subject"])
                if "subject" in case
                else not got["subject"]
            )
        )
    raise ValueError(f"unknown expectation {expect!r}")


def _run_one(case: dict) -> dict:
    start = time.perf_counter()
    try:
        got = _decide(case)
    except Exception as e:  # noqa: BLE001 - an error is a result here, not a crash
        return {"case": case, "error": f"{type(e).__name__}: {e}", "secs": time.perf_counter() - start}
    return {
        "case": case,
        "got": got,
        "route_ok": _route_ok(case, got),
        "exact_ok": _exact(case, got),
        "secs": time.perf_counter() - start,
    }


def _describe(got: dict) -> str:
    skip = ("kind", "via", "incident_source")
    details = ", ".join(f"{k}={v!r}" for k, v in got.items() if k not in skip and v)
    return f"{got['kind']}({details}) via {got['via']}"


def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.1f}%)" if d else "0/0"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--runs", type=int, default=3, help="times to run each case")
    parser.add_argument("--workers", type=int, default=6, help="cases in parallel")
    parser.add_argument("--group", help="only run cases in this group")
    parser.add_argument("--out", help="write every result to this JSON file")
    args = parser.parse_args()

    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    if not CONTINUE_ON:
        cases = [c for c in cases if c["expect"] != "continue"]
    if args.group:
        cases = [c for c in cases if c["group"] == args.group]
    _install_stubs()

    jobs = [(i, c) for i, c in enumerate(cases) for _ in range(args.runs)]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda job: {**_run_one(job[1]), "index": job[0]}, jobs))

    done = [r for r in results if "error" not in r]
    errors = [r for r in results if "error" in r]

    print(f"{len(cases)} cases x {args.runs} runs = {len(results)} agent decisions\n")
    print(f"route  (right source)   {_pct(sum(r['route_ok'] for r in done), len(done))}")
    print(f"exact  (right target)   {_pct(sum(r['exact_ok'] for r in done), len(done))}")
    print(f"errors (model failed)   {len(errors)}")
    fallbacks = sum(1 for r in done if r["got"].get("fallback"))
    if fallbacks:
        print(f"fell back to the KB     {fallbacks} (the agent model failed or chose no tool)")

    print("\nBy group                 route              exact")
    by_group = defaultdict(list)
    for r in done:
        by_group[r["case"]["group"]].append(r)
    for group, rs in by_group.items():
        route = _pct(sum(r["route_ok"] for r in rs), len(rs))
        exact = _pct(sum(r["exact_ok"] for r in rs), len(rs))
        print(f"  {group:<20} {route:<18} {exact}")

    per_case = defaultdict(list)
    for r in done:
        per_case[r["index"]].append(r)
    unstable = [rs for rs in per_case.values() if len({_describe(r["got"]) for r in rs}) > 1]
    print(f"\nCases decided differently across runs: {len(unstable)} of {len(per_case)}")

    secs = sorted(r["secs"] for r in done)
    if secs:
        p95 = secs[min(len(secs) - 1, int(0.95 * len(secs)))]
        print(f"Agent time per question: median {statistics.median(secs):.2f}s, p95 {p95:.2f}s, max {secs[-1]:.2f}s")
        steps = Counter(len(r["got"]["via"].split(" > ")) for r in done)
        print("Tool calls per question: " + ", ".join(f"{n}: {c}" for n, c in sorted(steps.items())))

    misses = [rs for rs in per_case.values() if not all(r["exact_ok"] for r in rs)]
    if misses:
        print("\nMisses (expected -> got, with how many runs got it):")
        for rs in sorted(misses, key=lambda rs: rs[0]["case"]["group"]):
            case = rs[0]["case"]
            ctx = f" [prev {case['prev']}]" if case.get("prev") else ""
            ctx += f" [after {case['history']}]" if case.get("history") else ""
            want = {k: v for k, v in case.items() if k not in ("group", "q", "prev", "history")}
            print(f"  [{case['group']}] {case['q']!r}{ctx}")
            print(f"      expected {want}")
            for desc, n in Counter(
                ("route ok, " if r["route_ok"] else "WRONG SOURCE, ") + _describe(r["got"])
                for r in rs if not r["exact_ok"]
            ).items():
                print(f"      {n}/{len(rs)} runs: {desc}")
    replies = [r for r in done if r["got"]["kind"] == "respond" and r["case"]["expect"] == "kb_or_respond"]
    if replies:
        print("\nThe agent's own replies to out-of-scope questions (check none states a fact):")
        for r in replies:
            print(f"  {r['case']['q']!r}: {r['got']['said']!r}")
    for r in errors:
        print(f"\nERROR {r['case']['q']!r}: {r['error']}")

    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
        print(f"\nWrote {len(results)} results to {args.out}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

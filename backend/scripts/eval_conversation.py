"""Measure the model-driven parts of voice turn taking against the live small model.

Run from the backend folder:
    python -m scripts.eval_conversation                       # every group in conversation_cases.json
    python -m scripts.eval_conversation --group end_of_turn   # one group

Groups:
  end_of_turn  has the person finished speaking? (eot.py). One small-model call per case.
  summary      the rolling summary of older turns (summary.py). One small-model call per case.
  talker_reply small talk the talker writes itself (TALKER_REPLIES_ENABLED). Two calls per case.
  relation     what a remark made while Genie works means (VOICE_RELATION_ENABLED). One call each.

Nothing is written anywhere: changing incidents and the incident editor are forced off.
"""

import argparse
import json
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ["AGENT_ACTIONS_ENABLED"] = "false"
os.environ["INCIDENT_ADMIN_ENABLED"] = "false"

from app import conversation, eot, personalize  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.schemas import HistoryTurn  # noqa: E402

CASES_FILE = Path(__file__).with_name("conversation_cases.json")

HISTORIES = {
    "p1_listing": [
        ("user", "Are there any P1s right now?"),
        (
            "assistant",
            "There are three active P1 incidents: Payments API returning 503 errors; Global VPN "
            "outage; Order sync to warehouse failing. Which one do you want an update on?",
        ),
    ],
    "kb_stt": [
        ("user", "How does speech to text work?"),
        ("assistant", "Speech to text turns audio into words with an acoustic and a language model."),
    ],
    "incident_payments": [
        ("user", "What's the latest on the payments outage?"),
        ("assistant", "This incident is in progress. The rollback has started and errors are dropping."),
    ],
}


def _history(name: str | None) -> str:
    turns = [HistoryTurn(role=r, text=t) for r, t in HISTORIES.get(name, [])]
    with conversation.conversation(turns):
        return conversation.render()


def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.1f}%)" if d else "0/0"


def eval_end_of_turn(cases: list[dict], workers: int) -> bool:
    s = get_settings()
    model_id = s.eot_model_id or s.talker_model_id
    if not model_id:
        print("end_of_turn: no model configured (EOT_MODEL_ID or TALKER_MODEL_ID)")
        return False
    detector = eot.ModelEndOfTurnDetector(model_id, s.eot_max_tokens)

    def run(case):
        start = time.perf_counter()
        try:
            p = detector.predict(case["partial"], _history(case.get("history")))
        except Exception as e:  # noqa: BLE001 - an error is a result here
            return {**case, "error": f"{type(e).__name__}: {e}", "ms": 0}
        return {**case, "p": p, "ms": (time.perf_counter() - start) * 1000}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, cases))
    ok = [r for r in results if r.get("p") is not None]
    right = [r for r in ok if (r["p"] >= s.eot_complete_threshold) == r["complete"]]
    print(f"end_of_turn ({len(cases)} cases, threshold {s.eot_complete_threshold})")
    print(f"  right         {_pct(len(right), len(cases))}")
    print(f"  no judgement  {len(cases) - len(ok)}")
    for want in (True, False):
        waits = [eot.wait_ms(r["p"], s) for r in ok if r["complete"] is want]
        if waits:
            label = "finished" if want else "mid-thought"
            print(f"  pause when {label:<12} median {statistics.median(waits):.0f} ms")
    if ok:
        times = sorted(r["ms"] for r in ok)
        p95 = times[min(len(times) - 1, int(0.95 * len(times)))]
        print(f"  model time    median {statistics.median(times):.0f} ms, p95 {p95:.0f} ms")
    for r in results:
        if r.get("p") is None or (r["p"] >= s.eot_complete_threshold) != r["complete"]:
            print(f"  MISS {r['partial']!r} expected complete={r['complete']} got {r.get('p', r.get('error'))}")
    return len(right) == len(cases)


def eval_summary(cases: list[dict], workers: int) -> bool:
    """Each case is a conversation to fold. The summary must stay within the word limit, name what
    was discussed (`mentions`, any case) and must not contain what was never said (`never`)."""
    from app import summary

    s = get_settings()
    ok = 0
    for case in cases:
        turns = [(t["role"], t["text"]) for t in case["turns"]]
        start = time.perf_counter()
        try:
            text = summary.summarize(turns) or ""
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR {case['name']}: {type(e).__name__}: {e}")
            continue
        ms = (time.perf_counter() - start) * 1000
        low = text.lower()
        missing = [m for m in case.get("mentions", []) if m.lower() not in low]
        invented = [n for n in case.get("never", []) if n.lower() in low]
        words = len(text.split())
        passed = not missing and not invented and 0 < words <= s.history_summary_max_words
        ok += passed
        print(f"  {'ok  ' if passed else 'MISS'} {case['name']}: {words} words in {ms:.0f} ms: {text!r}")
        if missing or invented:
            print(f"       missing {missing} invented {invented}")
    print(f"summary: {ok}/{len(cases)} right")
    return ok == len(cases)


def eval_talker_reply(cases: list[dict], workers: int) -> bool:
    """Each message is classified twice, without and with TALKER_REPLIES_ENABLED. With it, the
    category must still be right, and for small talk the reply must pass the checks; the time the
    talker takes either way is reported, since every voice turn waits for it."""
    from app import talker

    s = get_settings()

    def run(case, replies):
        s.talker_replies_enabled = replies
        start = time.perf_counter()
        try:
            got = talker.classify_turn(case["q"])
        except Exception as e:  # noqa: BLE001
            return None, 0.0, f"{type(e).__name__}: {e}"
        return got, (time.perf_counter() - start) * 1000, ""

    ok = 0
    times = {False: [], True: []}
    original = s.talker_replies_enabled
    with personalize.use(personalize.Address(None, hour=10)):
        for case in cases:
            results = {replies: run(case, replies) for replies in (False, True)}
            for replies, (_, ms, _) in results.items():
                if ms:
                    times[replies].append(ms)
            got, _, error = results[True]
            category = got.category if got else None
            reply = talker.check_reply(got.reply) if got else ""
            wanted = case["category"] if isinstance(case["category"], list) else [case["category"]]
            small_talk = not set(wanted) & set(talker.WORKER_CATEGORIES)
            passed = category in wanted and (bool(reply) or not small_talk)
            ok += passed
            shown = reply if reply or not got else f"REJECTED {got.reply!r}"
            print(f"  {'ok  ' if passed else 'MISS'} {case['q']!r}: {category} {shown!r} {error}")
    s.talker_replies_enabled = original
    print(f"talker_reply: {ok}/{len(cases)} right")
    for replies in (False, True):
        if times[replies]:
            print(f"  talker time, replies {'on ' if replies else 'off'}: median {statistics.median(times[replies]):.0f} ms")
    return ok == len(cases)


def eval_relation(cases: list[dict], workers: int) -> bool:
    """Something said while Genie works on a question: continuation, new question or cancel."""
    s = get_settings()
    s.voice_relation_enabled = True

    def run(case):
        start = time.perf_counter()
        try:
            got = eot.classify_relation(case["previous"], case["utterance"], _history(case.get("history")))
        except Exception as e:  # noqa: BLE001
            return {**case, "got": f"ERROR {type(e).__name__}: {e}", "ms": 0}
        return {**case, "got": got, "ms": (time.perf_counter() - start) * 1000}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, cases))
    right = [r for r in results if r["got"] == r["relation"]]
    print(f"relation ({len(cases)} cases)")
    print(f"  right         {_pct(len(right), len(cases))}")
    times = [r["ms"] for r in results if r["ms"]]
    if times:
        print(f"  model time    median {statistics.median(times):.0f} ms")
    for r in results:
        if r["got"] != r["relation"]:
            print(f"  MISS {r['previous']!r} + {r['utterance']!r}: expected {r['relation']}, got {r['got']}")
    return len(right) == len(cases)


GROUPS = {
    "end_of_turn": eval_end_of_turn,
    "summary": eval_summary,
    "talker_reply": eval_talker_reply,
    "relation": eval_relation,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--group", choices=sorted(GROUPS), help="only this group")
    parser.add_argument("--workers", type=int, default=4, help="cases in parallel")
    args = parser.parse_args()
    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    all_ok = True
    for name, fn in GROUPS.items():
        if args.group and name != args.group:
            continue
        all_ok &= fn(cases.get(name, []), args.workers)
        print()
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Measure how fast a voice turn starts talking, against the live models.

Run from the backend folder:
    python -m scripts.measure_latency                      # every question in latency_questions.json
    python -m scripts.measure_latency --out before.json    # keep the results to compare later
    python -m scripts.measure_latency --tts                # also time the first audio bytes

Each question is sent once, in turn, as a voice request to /api/chat/stream on a local server
started by this script (signed in as a test owner, no sign-in database touched). It reports, from
the moment the request is sent (in the browser: the moment the transcript is committed):

  first say      the first talker line (acknowledgement or small-talk reply), if any
  first answer   the first piece of the answer to speak (`spoken` or `spoken_part`)
  done           the final response

With --tts it also asks /api/tts for the first clip of each kind and adds the time to its first
audio bytes, which is roughly when the browser starts playing it. That costs ElevenLabs credits.

Changing incidents and the incident editor are forced off, so nothing is written anywhere. A voice
question costs about four Bedrock calls (talker, agent, answer model, retrieval).
"""

import argparse
import json
import os
import socket
import statistics
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

# Before the app reads its settings: this script must never write to the incident tables.
os.environ["AGENT_ACTIONS_ENABLED"] = "false"
os.environ["INCIDENT_ADMIN_ENABLED"] = "false"

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from app import auth, main, quota, users  # noqa: E402

QUESTIONS_FILE = Path(__file__).with_name("latency_questions.json")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve() -> str:
    tester = users.User(id=0, username="latency", name="", role=users.OWNER)
    main.app.dependency_overrides = {
        quota.chat_guard: lambda: tester,
        quota.speech_guard: lambda: None,
        auth.current_user: lambda: tester,
    }
    port = _free_port()
    # No lifespan: it would sync the configured accounts into the users database.
    server = uvicorn.Server(uvicorn.Config(main.app, port=port, lifespan="off", log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


def _tts_ms(client: httpx.Client, base: str, text: str) -> float | None:
    start = time.perf_counter()
    with client.stream("POST", f"{base}/api/tts", json={"text": text}) as res:
        if res.status_code != 200:
            return None
        for _ in res.iter_bytes():
            return (time.perf_counter() - start) * 1000
    return None


def _ask(client: httpx.Client, base: str, question: str, tts: bool) -> dict:
    out: dict = {"say_ms": None, "answer_ms": None, "done_ms": None, "say": "", "spoken": ""}
    start = time.perf_counter()
    with client.stream("POST", f"{base}/api/chat/stream", json={"message": question, "voice": True}) as res:
        for line in res.iter_lines():
            if not line:
                continue
            event = json.loads(line)
            at = (time.perf_counter() - start) * 1000
            kind = event.get("type")
            if kind == "say" and out["say_ms"] is None:
                out["say_ms"], out["say"] = at, event.get("text", "")
            elif kind in ("spoken", "spoken_part") and out["answer_ms"] is None:
                out["answer_ms"], out["first_part"] = at, event.get("text", "")
            elif kind == "done":
                out["done_ms"] = at
                out["spoken"] = event["response"].get("spoken", "")
                out["kind"] = event["response"].get("kind")
            elif kind == "error":
                out["error"] = event.get("message")
    out["spoken_words"] = len(out["spoken"].split())
    if tts:
        if out["say"]:
            ttfb = _tts_ms(client, base, out["say"])
            out["say_audio_ms"] = out["say_ms"] + ttfb if ttfb is not None else None
        first = out.get("first_part") or out["spoken"]
        start_at = out["answer_ms"] if out["answer_ms"] is not None else out["done_ms"]
        if first and start_at is not None:
            ttfb = _tts_ms(client, base, first)
            out["answer_audio_ms"] = start_at + ttfb if ttfb is not None else None
    return out


def _ms(value) -> str:
    return f"{value:6.0f}" if value is not None else "     -"


def _median(values) -> str:
    values = [v for v in values if v is not None]
    return f"{statistics.median(values):6.0f}" if values else "     -"


def _first_answer_audio(r: dict) -> float | None:
    return r.get("answer_audio_ms") if "answer_audio_ms" in r else r.get("answer_ms") or r.get("done_ms")


def _compare(base: str, questions: list[dict], setting: str, tts: bool, out: str | None) -> int:
    """Each question asked with `setting` off and on, alternating which goes first, so drift in
    the models' speed affects both alike."""
    from app.config import get_settings

    s = get_settings()
    if not isinstance(getattr(s, setting, None), bool):
        print(f"{setting} is not a boolean setting")
        return 2
    asked = [q for q in questions if q["group"] != "chat"]  # small talk never reaches the worker
    pairs = []
    with httpx.Client(timeout=60) as client:
        for i, q in enumerate(asked):
            got = {}
            for mode in ((False, True) if i % 2 == 0 else (True, False)):
                setattr(s, setting, mode)
                got[mode] = _ask(client, base, q["q"], tts)
            pairs.append({**q, "off": got[False], "on": got[True]})
            off, on = _first_answer_audio(got[False]), _first_answer_audio(got[True])
            print(
                f"[{q['group']:<8}] first answer {'audio' if tts else 'event'} off {_ms(off)}  on {_ms(on)}  "
                f"words {got[False]['spoken_words']:>3}/{got[True]['spoken_words']:<3} {q['q']!r}"
            )
    setattr(s, setting, False)

    def diffs(key):
        return [p["on"][key] - p["off"][key] for p in pairs if p["on"].get(key) is not None and p["off"].get(key) is not None]

    print(f"\n{setting}: on minus off, median over {len(pairs)} questions (negative = faster with it on)")
    for label, values in (
        ("first answer event", diffs("answer_ms")),
        ("done", diffs("done_ms")),
        ("first answer audio", [
            _first_answer_audio(p["on"]) - _first_answer_audio(p["off"])
            for p in pairs
            if _first_answer_audio(p["on"]) is not None and _first_answer_audio(p["off"]) is not None
        ]),
        ("spoken words", diffs("spoken_words")),
    ):
        if values:
            print(f"  {label:<20} {statistics.median(values):+7.0f}   ({len(values)} pairs)")
    for mode in ("off", "on"):
        print(f"  median first answer audio, {mode}: {_median(_first_answer_audio(p[mode]) for p in pairs)} ms")
    if out:
        Path(out).write_text(json.dumps(pairs, indent=2), encoding="utf-8")
    return 0


def main_() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--tts", action="store_true", help="also time the first audio bytes")
    parser.add_argument("--limit", type=int, default=20, help="at most this many questions")
    parser.add_argument("--out", help="write the results to this JSON file")
    parser.add_argument(
        "--ab",
        metavar="SETTING",
        help="compare a boolean setting off and on (e.g. spoken_sentence_streaming): each question "
        "is asked once each way, in alternating order, and the paired differences are reported",
    )
    args = parser.parse_args()

    questions = json.loads(QUESTIONS_FILE.read_text(encoding="utf-8"))[: args.limit]
    base = _serve()
    if args.ab:
        return _compare(base, questions, args.ab, args.tts, args.out)
    results = []
    with httpx.Client(timeout=60) as client:
        for q in questions:
            r = {**q, **_ask(client, base, q["q"], args.tts)}
            results.append(r)
            print(
                f"[{q['group']:<8}] say {_ms(r['say_ms'])}  answer {_ms(r['answer_ms'])}  "
                f"done {_ms(r['done_ms'])} ms  {r['spoken_words']:>3} words  {q['q']!r}"
                + (f"  ERROR {r['error']}" if r.get("error") else "")
            )

    print("\nMedians (ms)      first say  first answer   done   spoken words")
    groups = defaultdict(list)
    for r in results:
        groups[r["group"]].append(r)
    for name, rs in [("all", results), *groups.items()]:
        words = statistics.median(r["spoken_words"] for r in rs)
        print(
            f"  {name:<14} {_median(r['say_ms'] for r in rs)}      {_median(r['answer_ms'] for r in rs)}"
            f"   {_median(r['done_ms'] for r in rs)}   {words:>5.0f}"
        )
    if args.tts:
        print(
            f"  first audio (say or answer) {_median(min(filter(None, (r.get('say_audio_ms'), r.get('answer_audio_ms'))), default=None) for r in results)}"
            f"   first answer audio {_median(r.get('answer_audio_ms') for r in results)}"
        )
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"\nWrote {len(results)} results to {args.out}")
    return 1 if any(r.get("error") for r in results) else 0


if __name__ == "__main__":
    sys.exit(main_())

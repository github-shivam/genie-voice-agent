import { describe, expect, it, vi } from "vitest";
import { actOnRelation, createEndOfTurn, holdUtterance, mergeQuestions, routeUtterance } from "./turnTaking.js";

const base = {
  busy: true,
  speaking: false,
  current: { voice: true, committedAt: 1000, answerAudio: false },
  now: 2000,
  windowMs: 3000,
  bargeIn: false,
  justCutIn: false,
  queueSize: 1,
};

describe("routeUtterance", () => {
  it("merges speech that follows a pause before any of the answer was heard", () => {
    expect(routeUtterance(base)).toBe("merge");
  });

  it("merges even while a filler line is playing", () => {
    expect(routeUtterance({ ...base, speaking: true })).toBe("merge");
  });

  it("does not merge once the answer is audible", () => {
    const current = { ...base.current, answerAudio: true };
    expect(routeUtterance({ ...base, current })).toBe("queue");
    expect(routeUtterance({ ...base, current, speaking: true })).toBe("ask");
  });

  it("does not merge after the window, which is an upper bound", () => {
    expect(routeUtterance({ ...base, now: 1000 + 3000 })).toBe("merge");
    expect(routeUtterance({ ...base, now: 1000 + 3001 })).toBe("queue");
  });

  it("does not merge with a typed question, or with merging off", () => {
    expect(routeUtterance({ ...base, current: { ...base.current, voice: false } })).toBe("queue");
    expect(routeUtterance({ ...base, windowMs: 0 })).toBe("queue");
  });

  it("asks straight away when Genie is idle", () => {
    expect(routeUtterance({ ...base, busy: false })).toBe("ask");
  });

  it("lets a new question replace the one being prepared with barge-in, or right after cutting in", () => {
    expect(routeUtterance({ ...base, now: 9000, bargeIn: true })).toBe("ask");
    expect(routeUtterance({ ...base, now: 9000, justCutIn: true })).toBe("ask");
  });

  it("with barge-in, lets the model judge a remark when it can, and replaces the question when not", () => {
    expect(routeUtterance({ ...base, now: 9000, bargeIn: true, relationEnabled: true })).toBe("relation");
    expect(routeUtterance({ ...base, now: 9000, bargeIn: true, relationEnabled: false })).toBe("ask");
    // Merging by timing comes first, and needs no model.
    expect(routeUtterance({ ...base, bargeIn: true, relationEnabled: true })).toBe("merge");
    // Speaking or idle: there is nothing to judge.
    expect(routeUtterance({ ...base, now: 9000, bargeIn: true, relationEnabled: true, speaking: true })).toBe("ask");
    expect(routeUtterance({ ...base, busy: false, bargeIn: true, relationEnabled: true })).toBe("ask");
  });

  it("keeps speech heard while busy for later, or ignores it with queueing off", () => {
    expect(routeUtterance({ ...base, now: 9000 })).toBe("queue");
    expect(routeUtterance({ ...base, now: 9000, queueSize: 0 })).toBe("ignore");
  });
});

describe("actOnRelation", () => {
  it("follows the model's judgement while the question is still being worked on", () => {
    expect(actOnRelation("continuation", true)).toBe("merge");
    expect(actOnRelation("new_question", true)).toBe("ask");
    expect(actOnRelation("cancel", true)).toBe("cancel");
  });

  it("treats an unknown judgement as a new question, as barge-in always did", () => {
    expect(actOnRelation(null, true)).toBe("ask");
    expect(actOnRelation("something else", true)).toBe("ask");
  });

  it("asks the remark on its own once that question was answered or replaced meanwhile", () => {
    expect(actOnRelation("continuation", false)).toBe("ask");
    expect(actOnRelation("cancel", false)).toBe("ask");
  });
});

describe("holding and merging", () => {
  it("joins the parts with one space", () => {
    expect(mergeQuestions(" what is the ", " latency of TTS ")).toBe("what is the latency of TTS");
  });

  it("keeps up to `size` utterances and adds more speech to the last one", () => {
    let held = holdUtterance([], "first", 1);
    expect(held).toEqual(["first"]);
    held = holdUtterance(held, "second", 1);
    expect(held).toEqual(["first second"]);
    expect(holdUtterance(["a"], "b", 2)).toEqual(["a", "b"]);
    expect(holdUtterance([], "a", 0)).toEqual([]);
  });
});

// A fake clock and timers, so the schedule can be stepped through.
function fakeTime() {
  let t = 0;
  let timers = [];
  let next = 1;
  return {
    now: () => t,
    setTimer: (fn, ms) => {
      const id = next++;
      timers.push({ id, at: t + ms, fn });
      return id;
    },
    clearTimer: (id) => {
      timers = timers.filter((x) => x.id !== id);
    },
    async advance(ms) {
      const until = t + ms;
      for (;;) {
        timers.sort((a, b) => a.at - b.at);
        const due = timers[0];
        if (!due || due.at > until) break;
        timers.shift();
        t = due.at;
        due.fn();
        await Promise.resolve();
        await Promise.resolve();
      }
      t = until;
    },
  };
}

function detector(time, predict) {
  const commit = vi.fn();
  const eot = createEndOfTurn({
    predict,
    commit,
    stableMs: 250,
    timeoutMs: 700,
    fallbackMs: 800,
    now: time.now,
    setTimer: time.setTimer,
    clearTimer: time.clearTimer,
  });
  return { eot, commit };
}

describe("createEndOfTurn", () => {
  it("asks once the words are stable and commits after the pause the backend chose", async () => {
    const time = fakeTime();
    const predict = vi.fn(async () => ({ wait_ms: 500, source: "model" }));
    const { eot, commit } = detector(time, predict);
    eot.partial("how does");
    await time.advance(100);
    eot.partial("how does speech to text work");
    await time.advance(249);
    expect(predict).not.toHaveBeenCalled();
    await time.advance(1);
    expect(predict).toHaveBeenCalledWith("how does speech to text work", expect.any(AbortSignal));
    await time.advance(249); // 499 ms after the words last changed
    expect(commit).not.toHaveBeenCalled();
    await time.advance(1);
    expect(commit).toHaveBeenCalledTimes(1);
  });

  it("waits longer when the person is mid-thought", async () => {
    const time = fakeTime();
    const { eot, commit } = detector(time, async () => ({ wait_ms: 2500 }));
    eot.partial("what is the");
    await time.advance(2499);
    expect(commit).not.toHaveBeenCalled();
    await time.advance(1);
    expect(commit).toHaveBeenCalledTimes(1);
  });

  it("starts over when new words arrive, and ignores the stale answer", async () => {
    const time = fakeTime();
    let resolve;
    const predict = vi.fn(() => new Promise((r) => (resolve = r)));
    const { eot, commit } = detector(time, predict);
    eot.partial("what is the");
    await time.advance(250);
    eot.partial("what is the latency");
    resolve({ wait_ms: 0 });
    await time.advance(10);
    expect(commit).not.toHaveBeenCalled();
    expect(predict.mock.calls[0][1].aborted).toBe(true);
  });

  it("repeating the same words does not restart the pause", async () => {
    const time = fakeTime();
    const { eot, commit } = detector(time, async () => ({ wait_ms: 500 }));
    eot.partial("hello there");
    await time.advance(300);
    eot.partial("hello there");
    await time.advance(200);
    expect(commit).toHaveBeenCalledTimes(1);
  });

  it("uses the fixed pause when the detector fails", async () => {
    const time = fakeTime();
    const { eot, commit } = detector(time, async () => {
      throw new Error("down");
    });
    eot.partial("tell me about vad");
    await time.advance(799);
    expect(commit).not.toHaveBeenCalled();
    await time.advance(1);
    expect(commit).toHaveBeenCalledTimes(1);
  });

  it("uses the fixed pause when the detector is too slow", async () => {
    const time = fakeTime();
    const predict = vi.fn(
      (text, signal) => new Promise((_, reject) => signal.addEventListener("abort", () => reject(new Error("abort")))),
    );
    const { eot, commit } = detector(time, predict);
    eot.partial("tell me about vad");
    await time.advance(250 + 700); // asked at 250, given up at 950: past the 800 ms pause already
    expect(commit).toHaveBeenCalledTimes(1);
  });

  it("does nothing after reset", async () => {
    const time = fakeTime();
    const { eot, commit } = detector(time, async () => ({ wait_ms: 500 }));
    eot.partial("hello");
    eot.reset();
    await time.advance(5000);
    expect(commit).not.toHaveBeenCalled();
  });
});

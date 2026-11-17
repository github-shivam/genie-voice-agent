// Turn taking in voice mode: when a turn is over, and what to do with something the person says
// while Genie is still busy with their last question. Nothing here looks at the words themselves:
// decisions come from timing, from what Genie is doing, and from the backend's end-of-turn model.

// What to do with a transcript that has just been committed.
//   "merge":  the person paused mid-thought and went on. The question being prepared is abandoned
//             and asked again with both parts, as one question.
//   "ask":    a question of its own (Genie is idle, is speaking and was interrupted, or a new
//             question may replace the one being prepared).
//   "queue":  Genie is working, it is too late to merge, and questions may not be replaced: keep it
//             and ask it once the current answer has finished.
//   "ignore": as "queue", with queueing off.
//
// `current` is the question being prepared: { voice, committedAt, answerAudio }. It may only be
// merged with while none of its answer has been heard and within `windowMs` of being sent.
//   "relation": barge-in is on and the backend's model may judge it (`relationEnabled`): ask it
//             whether this goes on with the question, is a new one, or cancels it.
export function routeUtterance({
  busy,
  speaking,
  current,
  now,
  windowMs,
  bargeIn,
  justCutIn,
  queueSize,
  relationEnabled = false,
}) {
  if (
    busy &&
    current?.voice &&
    !current.answerAudio &&
    windowMs > 0 &&
    now - current.committedAt <= windowMs
  ) {
    return "merge";
  }
  if (speaking || !busy || justCutIn) return "ask";
  if (bargeIn) return relationEnabled && current ? "relation" : "ask";
  return queueSize > 0 ? "queue" : "ignore";
}

// What to do once the model has judged a remark made while Genie worked (`relation` from
// /api/voice/relation, or null if it could not be asked). `sameTurn`: the question it was about is
// still the current one and still being worked on.
//   "merge":  it goes on with that question: ask both as one
//   "ask":    a new question (also the answer when the model could not judge, as barge-in did)
//   "cancel": stop working on the question and ask nothing
//   "ask" too when the question has meanwhile been answered or replaced: then it stands alone.
export function actOnRelation(relation, sameTurn) {
  if (!sameTurn) return "ask";
  if (relation === "continuation") return "merge";
  if (relation === "cancel") return "cancel";
  return "ask";
}

// The question made of a first part and what the person went on to say.
export const mergeQuestions = (first, rest) => `${first.trim()} ${rest.trim()}`.trim();

// Keep `text` to ask later: a new entry while there is room, else added to the last one.
export function holdUtterance(held, text, size) {
  if (size <= 0) return held;
  if (held.length < size) return [...held, text];
  return [...held.slice(0, -1), mergeQuestions(held[held.length - 1], text)];
}

// Decides when to send a turn while the person is talking, instead of a fixed pause.
//
// Every partial transcript is passed to `partial(text)`. Once the words have not changed for
// `stableMs`, `predict(text, signal)` asks the backend whether the person has finished; it resolves
// with { wait_ms }. The turn is committed (`commit()`) once the words have been unchanged for
// `wait_ms`. If the prediction fails or takes longer than `timeoutMs`, `fallbackMs` is used. New
// words cancel everything and start over. `reset()` after a turn has been sent.
//
// `now`, `setTimer` and `clearTimer` are replaceable for tests.
export function createEndOfTurn({
  predict,
  commit,
  stableMs,
  timeoutMs,
  fallbackMs,
  onDecision = () => {},
  now = () => Date.now(),
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
}) {
  let text = "";
  let changedAt = 0;
  let stableTimer = null;
  let commitTimer = null;
  let asking = null;
  let generation = 0; // bumped whenever the words change, so stale results are ignored

  function clear() {
    clearTimer(stableTimer);
    clearTimer(commitTimer);
    stableTimer = null;
    commitTimer = null;
    asking?.abort();
    asking = null;
    generation++;
  }

  function scheduleCommit(waitMs, gen) {
    if (gen !== generation || !text) return;
    const delay = Math.max(0, changedAt + waitMs - now());
    commitTimer = setTimer(() => {
      commitTimer = null;
      if (gen === generation && text) commit();
    }, delay);
  }

  async function ask(gen) {
    const controller = new AbortController();
    asking = controller;
    const timeout = setTimer(() => controller.abort(), timeoutMs);
    let wait = fallbackMs;
    let source = "fallback";
    const asked = now();
    try {
      const res = await predict(text, controller.signal);
      if (gen === generation && typeof res?.wait_ms === "number") {
        wait = res.wait_ms;
        source = res.source || "model";
      }
    } catch {
      // slow, failed or cancelled: the fixed pause
    } finally {
      clearTimer(timeout);
      if (asking === controller) asking = null;
    }
    if (gen !== generation) return;
    onDecision({ waitMs: wait, source, tookMs: now() - asked });
    scheduleCommit(wait, gen);
  }

  return {
    partial(next) {
      const t = (next || "").trim();
      if (t === text) return; // the same words again: the pause goes on
      clear();
      text = t;
      changedAt = now();
      if (!t) return;
      const gen = generation;
      stableTimer = setTimer(() => {
        stableTimer = null;
        ask(gen);
      }, stableMs);
    },
    reset() {
      clear();
      text = "";
    },
    // When the words last changed: about when the person stopped talking.
    lastChangeAt: () => changedAt,
  };
}

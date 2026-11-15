import { describe, expect, it } from "vitest";
import { createSpeechDetector } from "./useVoiceActivity.js";

// Feed one probability per 32 ms frame, like the Silero v5 model does.
function run(strict, probabilities) {
  const events = [];
  const detect = createSpeechDetector({
    strict: () => strict,
    onSpeechStart: () => events.push("start"),
    onSpeechEnd: () => events.push("end"),
  });
  probabilities.forEach((p, i) => detect(p, i * 32));
  return events;
}

const frames = (p, n) => Array(n).fill(p);

describe("createSpeechDetector", () => {
  it("reports speech at once while Genie is silent, using the sensitive threshold", () => {
    expect(run(false, frames(0.4, 2))).toEqual(["start"]);
  });

  it("ignores a probability that would pass the idle threshold while Genie speaks", () => {
    expect(run(true, frames(0.5, 40))).toEqual([]);
  });

  it("needs about 250 ms of continuous speech while Genie speaks", () => {
    expect(run(true, frames(0.9, 7))).toEqual([]); // 224 ms
    expect(run(true, frames(0.9, 9))).toEqual(["start"]); // 256 ms
  });

  it("is not broken by a brief dip in probability", () => {
    expect(run(true, [...frames(0.9, 5), 0.5, 0.5, ...frames(0.9, 5)])).toEqual(["start"]);
  });

  it("starts over after a long dip", () => {
    expect(run(true, [...frames(0.9, 6), ...frames(0.1, 6), ...frames(0.9, 6)])).toEqual([]);
  });

  it("reports the end once it has been quiet for a while, and a new start afterwards", () => {
    const speech = frames(0.9, 10);
    expect(run(true, [...speech, ...frames(0.05, 15)])).toEqual(["start", "end"]);
    expect(run(true, [...speech, ...frames(0.05, 15), ...speech])).toEqual(["start", "end", "start"]);
  });

  it("does not end speech on a pause shorter than the silence window", () => {
    expect(run(true, [...frames(0.9, 10), ...frames(0.05, 5), ...frames(0.9, 10)])).toEqual(["start"]);
  });
});

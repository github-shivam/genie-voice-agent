import { afterEach, describe, expect, it, vi } from "vitest";
import { createSpeechDetector, microphoneStream } from "./useVoiceActivity.js";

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

// A microphone track whose stop() can be checked, and a stand-in MediaStream holding tracks.
const fakeTrack = () => {
  const track = { readyState: "live", stop: vi.fn() };
  track.clone = vi.fn(() => ({ readyState: "live", stop: vi.fn() }));
  return track;
};
class FakeMediaStream {
  constructor(tracks) {
    this.tracks = tracks;
  }
  getTracks() {
    return this.tracks;
  }
}

describe("microphoneStream", () => {
  let getUserMedia;
  const setup = (impl) => {
    vi.useFakeTimers();
    getUserMedia = vi.fn(impl);
    vi.stubGlobal("MediaStream", FakeMediaStream);
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  };
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("shares a clone of Scribe's live track", async () => {
    setup();
    const track = fakeTrack();
    const stream = await microphoneStream(() => track, () => false);
    expect(stream.getTracks()).toEqual([track.clone.mock.results[0].value]);
    expect(getUserMedia).not.toHaveBeenCalled();
  });

  it("captures its own stream when Scribe's track never shows up", async () => {
    const own = new FakeMediaStream([fakeTrack()]);
    setup(async () => own);
    const pending = microphoneStream(() => null, () => false);
    await vi.advanceTimersByTimeAsync(3000);
    expect(await pending).toBe(own);
  });

  it("never asks for the microphone when closed while waiting for Scribe's track", async () => {
    setup(async () => new FakeMediaStream([fakeTrack()]));
    let cancelled = false;
    const pending = microphoneStream(() => null, () => cancelled);
    const outcome = expect(pending).rejects.toThrow("closed while loading");
    await vi.advanceTimersByTimeAsync(500);
    cancelled = true;
    await vi.advanceTimersByTimeAsync(3000);
    await outcome;
    expect(getUserMedia).not.toHaveBeenCalled();
  });

  it("stops its own stream when closed while the microphone was being opened", async () => {
    let grant;
    setup(() => new Promise((resolve) => (grant = resolve)));
    let cancelled = false;
    const pending = microphoneStream(() => null, () => cancelled);
    const outcome = expect(pending).rejects.toThrow("closed while loading");
    await vi.advanceTimersByTimeAsync(3000);
    expect(getUserMedia).toHaveBeenCalledOnce();
    cancelled = true;
    const track = fakeTrack();
    grant(new FakeMediaStream([track]));
    await outcome;
    expect(track.stop).toHaveBeenCalled();
  });

  it("stops the cloned track when closed just as it was shared", async () => {
    setup();
    let cancelled = false;
    const track = fakeTrack();
    const getTrack = () => {
      cancelled = true; // voice mode closes in the same moment
      return track;
    };
    await expect(microphoneStream(getTrack, () => cancelled)).rejects.toThrow("closed while loading");
    expect(track.clone.mock.results[0].value.stop).toHaveBeenCalled();
    expect(track.stop).not.toHaveBeenCalled(); // Scribe's own track keeps running
  });
});
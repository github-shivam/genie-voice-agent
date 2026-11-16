import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The hook only needs state and refs; plain stand-ins let it run without rendering anything.
vi.mock("react", () => ({
  useRef: (current) => ({ current }),
  useState: (initial) => {
    const state = { value: initial };
    return [state, (v) => (state.value = v)];
  },
}));

vi.mock("../api.js", () => ({ ttsStream: vi.fn() }));

import { ttsStream } from "../api.js";
import { STALL_MS, useSpeechQueue } from "./useSpeechQueue.js";

class FakeAudio {
  constructor() {
    this.currentTime = 0;
    this.error = null;
    this.paused = true;
    FakeAudio.last = this;
  }
  play() {
    this.paused = false;
    return Promise.resolve();
  }
  pause() {
    this.paused = true;
  }
}

function setup() {
  const queue = useSpeechQueue();
  const playing = () => queue.playing.value;
  return { queue, playing };
}

function streamWith(audio) {
  return { audio, cached: new Promise(() => {}), abort: vi.fn(), spokenText: "hi" };
}

const flush = () => vi.advanceTimersByTimeAsync(0);

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("Audio", FakeAudio);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.mocked(ttsStream).mockReset();
});

describe("useSpeechQueue", () => {
  it("moves on and reports when the audio fires an error during playback", async () => {
    const audio = new FakeAudio();
    vi.mocked(ttsStream).mockResolvedValue(streamWith(audio));
    const { queue, playing } = setup();
    const onError = vi.fn();

    queue.enqueue({ id: 1, text: "hi", kind: "answer", onError });
    await flush();
    expect(playing()?.id).toBe(1);

    audio.error = { message: "decode failed" };
    audio.onerror();

    expect(onError).toHaveBeenCalledWith("decode failed");
    expect(playing()).toBeNull();
    expect(audio.paused).toBe(true);
  });

  it("plays the next clip after a failed one", async () => {
    const first = new FakeAudio();
    const second = new FakeAudio();
    vi.mocked(ttsStream)
      .mockResolvedValueOnce(streamWith(first))
      .mockResolvedValueOnce(streamWith(second));
    const { queue, playing } = setup();

    queue.enqueue({ id: 1, text: "a", kind: "talker" });
    queue.enqueue({ id: 2, text: "b", kind: "answer" });
    await flush();
    first.onerror();
    await flush();

    expect(playing()?.id).toBe(2);
    expect(second.paused).toBe(false);
  });

  it("gives up on a clip whose playback position stops moving", async () => {
    const audio = new FakeAudio();
    vi.mocked(ttsStream).mockResolvedValue(streamWith(audio));
    const { queue, playing } = setup();
    const onError = vi.fn();

    queue.enqueue({ id: 1, text: "hi", kind: "answer", onError });
    await flush();
    // Audible for a few seconds, then the stream stalls.
    for (let t = 1; t <= 3; t++) {
      audio.currentTime = t;
      await vi.advanceTimersByTimeAsync(1000);
    }
    await vi.advanceTimersByTimeAsync(STALL_MS - 1000);
    expect(playing()?.id).toBe(1);
    await vi.advanceTimersByTimeAsync(2000);

    expect(onError).toHaveBeenCalledOnce();
    expect(playing()).toBeNull();
  });

  it("gives up when the TTS request never answers", async () => {
    vi.mocked(ttsStream).mockReturnValue(new Promise(() => {}));
    const { queue, playing } = setup();
    const onError = vi.fn();

    queue.enqueue({ id: 1, text: "hi", kind: "answer", onError });
    await vi.advanceTimersByTimeAsync(STALL_MS + 2000);

    expect(onError).toHaveBeenCalledOnce();
    expect(playing()).toBeNull();
  });

  it("does not time out a clip that keeps playing", async () => {
    const audio = new FakeAudio();
    vi.mocked(ttsStream).mockResolvedValue(streamWith(audio));
    const { queue, playing } = setup();
    const onError = vi.fn();

    queue.enqueue({ id: 1, text: "hi", kind: "answer", onError });
    await flush();
    for (let t = 1; t <= 60; t++) {
      audio.currentTime = t;
      await vi.advanceTimersByTimeAsync(1000);
    }
    expect(playing()?.id).toBe(1);
    audio.onended();

    expect(onError).not.toHaveBeenCalled();
    expect(playing()).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("stops the stall timer when the clip is stopped", async () => {
    const audio = new FakeAudio();
    vi.mocked(ttsStream).mockResolvedValue(streamWith(audio));
    const { queue } = setup();
    const onError = vi.fn();

    queue.enqueue({ id: 1, text: "hi", kind: "answer", onError });
    await flush();
    queue.stop();
    await vi.advanceTimersByTimeAsync(STALL_MS * 2);

    expect(onError).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });
});

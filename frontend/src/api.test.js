import { afterEach, describe, expect, it, vi } from "vitest";
import { cancelAction, chatStream, confirmAction } from "./api.js";

// A streaming /api/chat/stream response made of the given events, split awkwardly on purpose.
function stubStream(events) {
  const body = events.map((e) => JSON.stringify(e)).join("\n") + "\n";
  const encoder = new TextEncoder();
  const bytes = encoder.encode(body);
  const stream = new ReadableStream({
    start(controller) {
      for (let i = 0; i < bytes.length; i += 7) controller.enqueue(bytes.slice(i, i + 7));
      controller.close();
    },
  });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(stream, { status: 200 })));
}

const RESPONSE = { answer: "Read this.", spoken: "First. Second.", grounded: true, sources: [] };

afterEach(() => vi.unstubAllGlobals());

describe("chatStream", () => {
  it("reports each spoken sentence as it arrives, in order, and then the final response", async () => {
    stubStream([
      { type: "say", kind: "ack", text: "Okay." },
      { type: "spoken_part", text: "First." },
      { type: "spoken_part", text: "Second." },
      { type: "answer", text: "Read this." },
      { type: "done", response: RESPONSE },
    ]);
    const calls = [];
    const res = await chatStream("q", null, [], {
      voice: true,
      onSay: (kind, text) => calls.push(["say", kind, text]),
      onSpoken: (text) => calls.push(["spoken", text]),
      onSpokenPart: (text) => calls.push(["part", text]),
      onAnswer: (text) => calls.push(["answer", text]),
    });
    expect(calls).toEqual([
      ["say", "ack", "Okay."],
      ["part", "First."],
      ["part", "Second."],
      ["answer", "Read this."],
    ]);
    expect(res.spoken).toBe("First. Second.");
  });

  it("still reports a single spoken text as before", async () => {
    stubStream([
      { type: "spoken", text: "All of it." },
      { type: "done", response: { ...RESPONSE, spoken: "All of it." } },
    ]);
    const spoken = vi.fn();
    await chatStream("q", null, [], { voice: true, onSpoken: spoken, onAnswer: () => {} });
    expect(spoken).toHaveBeenCalledWith("All of it.");
  });

  it("does not fail when no one listens for sentence parts", async () => {
    stubStream([
      { type: "spoken_part", text: "First." },
      { type: "done", response: RESPONSE },
    ]);
    await expect(chatStream("q", null, [], { onSpoken: () => {}, onAnswer: () => {} })).resolves.toEqual(RESPONSE);
  });
});

describe("confirmAction and cancelAction", () => {
  function stubFetch(status, body) {
    const fetch = vi.fn(async () => new Response(JSON.stringify(body), { status }));
    vi.stubGlobal("fetch", fetch);
    return fetch;
  }

  it("confirms the change with its id and returns Genie's report", async () => {
    const report = { ...RESPONSE, kind: "incident", answer: "Done." };
    const fetch = stubFetch(200, report);
    await expect(confirmAction("abc123")).resolves.toEqual(report);
    expect(fetch).toHaveBeenCalledWith("/api/actions/abc123/confirm", { method: "POST" });
  });

  it("cancels the change with its id", async () => {
    const fetch = stubFetch(200, { ok: true });
    await expect(cancelAction("abc123")).resolves.toEqual({ ok: true });
    expect(fetch).toHaveBeenCalledWith("/api/actions/abc123/cancel", { method: "POST" });
  });

  it("rejects with the backend's reason and status once the change is gone", async () => {
    stubFetch(404, { detail: "This change has expired or was already handled. Nothing was written." });
    const error = await confirmAction("abc123").catch((e) => e);
    expect(error.status).toBe(404);
    expect(error.message).toMatch(/Nothing was written/);
  });
});

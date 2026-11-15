import { describe, expect, it } from "vitest";
import { chatHistory, INTERRUPTED_NOTE } from "./history.js";

const user = (id, text) => ({ id, role: "user", text });
const genie = (id, text, extra = {}) => ({ id, role: "assistant", text, ...extra });

describe("chatHistory", () => {
  it("sends the last turns, trimmed, without errors or empty messages", () => {
    const messages = [user(1, " hi "), { id: 2, role: "error", text: "boom" }, genie(3, "  "), genie(4, "Hello.")];
    expect(chatHistory(messages)).toEqual([
      { role: "user", text: "hi" },
      { role: "assistant", text: "Hello." },
    ]);
  });

  it("tells the model that an interrupted answer was cut off", () => {
    const history = chatHistory([user(1, "q"), genie(2, "Long answer.", { interrupted: true })]);
    expect(history[1].text).toBe("Long answer." + INTERRUPTED_NOTE);
    expect(history[1].text).toContain("[The user interrupted this answer while it was being spoken.]");
  });

  it("never cuts the note off, however long the answer is", () => {
    const history = chatHistory([genie(1, "word ".repeat(500), { interrupted: true })]);
    expect(history[0].text.endsWith(INTERRUPTED_NOTE)).toBe(true);
    expect(history[0].text.length).toBeLessThan(600 + INTERRUPTED_NOTE.length + 1);
  });

  it("marks the answer being cut off by the question this history is for", () => {
    const messages = [user(1, "q"), genie(2, "Answer.")];
    expect(chatHistory(messages, 2)[1].text.endsWith(INTERRUPTED_NOTE)).toBe(true);
    expect(chatHistory(messages)[1].text).toBe("Answer.");
  });

  it("only ever marks assistant messages", () => {
    const history = chatHistory([{ ...user(1, "q"), interrupted: true }]);
    expect(history[0].text).toBe("q");
  });
});

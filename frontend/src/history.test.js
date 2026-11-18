import { describe, expect, it } from "vitest";
import { HISTORY_SEND_MAX_CHARS, HISTORY_SEND_TURNS } from "./config.js";
import { abandonedIds, chatHistory, INTERRUPTED_NOTE } from "./history.js";

const user = (id, text) => ({ id, role: "user", text });
const genie = (id, text, extra = {}) => ({ id, role: "assistant", text, ...extra });
const withoutId = (turn) => {
  const { id: _id, ...rest } = turn;
  return rest;
};

describe("chatHistory", () => {
  it("sends the turns, trimmed, without errors or empty messages", () => {
    const messages = [user(1, " hi "), { id: 2, role: "error", text: "boom" }, genie(3, "  "), genie(4, "Hello.")];
    expect(chatHistory(messages).map(withoutId)).toEqual([
      { role: "user", text: "hi" },
      { role: "assistant", text: "Hello." },
    ]);
  });

  it("sends each message's id after one made for the page, as the backend accepts", () => {
    const [a, b] = chatHistory([user(7, "q"), genie(8, "Answer.")]);
    expect(a.id).toMatch(/^[A-Za-z0-9-]{1,80}$/);
    expect(a.id.endsWith("-7") && b.id.endsWith("-8")).toBe(true);
    expect(a.id.slice(0, -2)).toBe(b.id.slice(0, -2));
    expect(chatHistory([user(7, "q")])[0].id).toBe(a.id); // the same message keeps its id
  });

  it("sends the recent turns and leaves the budget to the backend", () => {
    const many = Array.from({ length: 50 }, (_, i) => user(i, `q${i}`));
    const sent = chatHistory(many);
    expect(sent).toHaveLength(HISTORY_SEND_TURNS);
    expect(sent.at(-1).text).toBe("q49");
    expect(HISTORY_SEND_TURNS).toBeLessThanOrEqual(40); // what the backend accepts
  });

  it("tells the model that an interrupted answer was cut off", () => {
    const history = chatHistory([user(1, "q"), genie(2, "Long answer.", { interrupted: true })]);
    expect(history[1].text).toBe("Long answer." + INTERRUPTED_NOTE);
    expect(history[1].text).toContain("[The user interrupted this answer while it was being spoken.]");
  });

  it("never cuts the note off, and stays within what the backend accepts", () => {
    const history = chatHistory([genie(1, "word ".repeat(2000), { interrupted: true })]);
    expect(history[0].text.endsWith(INTERRUPTED_NOTE)).toBe(true);
    expect(history[0].text.length).toBeLessThanOrEqual(HISTORY_SEND_MAX_CHARS);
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

  it("sends what was said aloud for an answer spoken in voice mode", () => {
    const written = "**Barge-in** lets callers interrupt.\n\n- Detect speech";
    const history = chatHistory([genie(1, written, { voice: true, spoken: "Barge-in lets callers interrupt." })]);
    expect(withoutId(history[0])).toEqual({
      role: "assistant",
      text: written,
      spoken: "Barge-in lets callers interrupt.",
      detail: true,
    });
  });

  it("says when nothing more was shown than was said", () => {
    const history = chatHistory([genie(1, "Hi there.", { voice: true, spoken: "Hi there." })]);
    expect(history[0].detail).toBe(false);
  });

  it("adds the interruption note to what was said aloud too", () => {
    const history = chatHistory([genie(1, "Long.", { voice: true, spoken: "Short.", interrupted: true })]);
    expect(history[0].spoken).toBe("Short." + INTERRUPTED_NOTE);
  });

  it("sends no spoken text for typed chat", () => {
    expect(withoutId(chatHistory([genie(1, "Answer.", { spoken: "Answer." })])[0])).toEqual({
      role: "assistant",
      text: "Answer.",
    });
  });
});

describe("abandonedIds", () => {
  // The turn being answered: question 1, with answer 2 once its first piece has arrived.
  const turn = (answerMsgId) => ({ userMsgId: 1, answerMsgId });
  const leftOut = (messages, ids) => messages.filter((m) => !ids.includes(m.id)).map((m) => m.id);
  const messages = [user(0, "Earlier."), user(1, "What is"), genie(2, "Half an")];

  it("leaves out the replaced question and its partial answer on a merge", () => {
    const ids = abandonedIds(turn(2), { replaces: 1, inProgress: true });
    expect(ids).toEqual([1, 2]);
    expect(leftOut(messages, ids)).toEqual([0]);
  });

  it("keeps the question but leaves out its partial answer when a new question replaces it", () => {
    const ids = abandonedIds(turn(2), { inProgress: true });
    expect(ids).toEqual([2]);
    expect(leftOut(messages, ids)).toEqual([0, 1]);
  });

  it("keeps a finished answer", () => {
    expect(abandonedIds(turn(2), { inProgress: false })).toEqual([]);
    expect(abandonedIds(turn(2), { replaces: 1, inProgress: false })).toEqual([1]);
  });

  it("leaves out nothing more when no answer has arrived yet", () => {
    expect(abandonedIds(turn(null), { inProgress: true })).toEqual([]);
    expect(abandonedIds(turn(null), { replaces: 1, inProgress: true })).toEqual([1]);
    expect(abandonedIds(null, { inProgress: true })).toEqual([]);
  });
});
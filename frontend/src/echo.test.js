import { describe, expect, it } from "vitest";
import { ECHO_TAIL_MS, hasWords, isEchoOf, isEchoOfPlayback, tokenize } from "./echo.js";

const ACK = "Okay, checking on the payments outage for you now.";
const ANSWER =
  "The payments outage is a priority one incident. Three teams are blocking it, and the vendor has not replied yet.";

describe("tokenize", () => {
  it("writes digits as words and drops apostrophes", () => {
    expect(tokenize("P1 has 45 users, it's 3")).toEqual(["p", "one", "has", "forty", "five", "users", "its", "three"]);
    expect(tokenize("forty-five")).toEqual(["forty", "five"]);
    expect(tokenize("1200")).toEqual(["one", "thousand", "two", "hundred"]);
  });

  it("has no words in an empty or punctuation-only string", () => {
    expect(hasWords("")).toBe(false);
    expect(hasWords(" ... ")).toBe(false);
    expect(hasWords(undefined)).toBe(false);
  });
});

describe("isEchoOf", () => {
  it("recognizes an exact echo of a sentence", () => {
    expect(isEchoOf("okay checking on the payments outage for you now", ACK)).toBe(true);
  });

  it("recognizes an echo of just the start of a clip (a partial transcript)", () => {
    expect(isEchoOf("okay checking on the payments", ACK)).toBe(true);
  });

  it("recognizes an echo with one misheard word", () => {
    expect(isEchoOf("okay checking on the payment outage for you now", ACK)).toBe(true);
  });

  it("recognizes an echo of a number-heavy sentence given the normalized spoken text", () => {
    expect(isEchoOf("3 teams are blocking it", "three teams are blocking it")).toBe(true);
    expect(isEchoOf("three teams are blocking it", "Three teams are blocking it")).toBe(true);
    expect(isEchoOf("the P1 has 45 users affected", "the P one has forty-five users affected")).toBe(true);
    expect(isEchoOf("incident ten thousand two is blocked", "incident 10002 is blocked")).toBe(true);
  });

  it("does not take an interruption for echo", () => {
    expect(isEchoOf("wait, what about the VPN?", ANSWER)).toBe(false);
    expect(isEchoOf("what about the vpn issue", ANSWER)).toBe(false);
  });

  it("does not take a question that repeats a few of Genie's words for echo", () => {
    expect(isEchoOf("is the payments outage resolved", ANSWER)).toBe(false);
    expect(isEchoOf("who is blocking the payments outage", ANSWER)).toBe(false);
  });

  it("does not match scattered words that merely occur in the text", () => {
    // Every word is in the answer, but not in Genie's order.
    expect(isEchoOf("vendor the teams outage payments blocking", ANSWER)).toBe(false);
  });

  it("treats a bare stop or wait as the person unless Genie is saying exactly that", () => {
    expect(isEchoOf("stop", ANSWER)).toBe(false);
    expect(isEchoOf("wait", "Please wait for the vendor to reply.")).toBe(false);
    expect(isEchoOf("hold on", ANSWER)).toBe(false);
    expect(isEchoOf("wait", "Wait.")).toBe(true);
    expect(isEchoOf("Stop!", "stop")).toBe(true);
  });

  it("matches a one or two word fragment only when it is all there in order", () => {
    expect(isEchoOf("payments outage", ANSWER)).toBe(true);
    expect(isEchoOf("outage payments", ANSWER)).toBe(false);
    expect(isEchoOf("bananas", ANSWER)).toBe(false);
  });

  it("is not echo when there is nothing heard or nothing said", () => {
    expect(isEchoOf("", ANSWER)).toBe(false);
    expect(isEchoOf("hello there friend", "")).toBe(false);
  });

  it("does not accept a mismatch at the very end as a misheard word", () => {
    expect(isEchoOf("checking on banana", ACK)).toBe(false);
  });

  it("copes with identifiers, which the speech engine reads out in its own way", () => {
    const said = "Priority P1 incident INC0010002 affects 3 teams right now.";
    expect(isEchoOf("priority p one incident inc zero zero one zero zero zero two affects three teams right now", said)).toBe(true);
    expect(isEchoOf("priority P one incident affects 3 teams right now", said)).toBe(true);
  });
});

describe("isEchoOfPlayback", () => {
  const now = 100_000;

  it("checks the clip that is playing", () => {
    expect(isEchoOfPlayback("three teams are blocking it", [{ text: ANSWER, at: null }], now)).toBe(true);
  });

  it("checks a clip that ended within the tail", () => {
    const clips = [{ text: ANSWER, at: now - (ECHO_TAIL_MS - 200) }];
    expect(isEchoOfPlayback("three teams are blocking it", clips, now)).toBe(true);
  });

  it("does not check a clip that ended longer ago: the person may repeat Genie's words", () => {
    const clips = [{ text: ANSWER, at: now - 3000 }];
    // A real follow-up that repeats the answer word for word is a question once the tail has passed.
    expect(isEchoOfPlayback("the payments outage is a priority one incident", clips, now)).toBe(false);
    expect(isEchoOfPlayback("is the payments outage resolved", clips, now)).toBe(false);
  });

  it("judges by when the person started talking, not when the transcript arrived", () => {
    const clips = [{ text: ANSWER, at: now - 2000 }];
    const startedWhileSpeaking = now - 2400;
    expect(isEchoOfPlayback("three teams are blocking it", clips, startedWhileSpeaking)).toBe(true);
    expect(isEchoOfPlayback("three teams are blocking it", clips, now)).toBe(false);
  });

  it("is not echo when nothing was said", () => {
    expect(isEchoOfPlayback("three teams are blocking it", [], now)).toBe(false);
  });

  it("ignores empty speech", () => {
    expect(isEchoOfPlayback("", [{ text: ANSWER, at: null }], now)).toBe(false);
  });
});

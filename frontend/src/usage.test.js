import { describe, expect, it } from "vitest";
import { usageLabel } from "./usage.js";

describe("usageLabel", () => {
  it("says how many questions are left this hour", () => {
    expect(usageLabel({ limit: 30, remaining: 18, resets_in_secs: 1200 })).toBe("18 of 30 questions left this hour");
    expect(usageLabel({ limit: 30, remaining: 30, resets_in_secs: null })).toBe("30 of 30 questions left this hour");
    expect(usageLabel({ limit: 1, remaining: 1, resets_in_secs: null })).toBe("1 of 1 question left this hour");
  });

  it("says when the next question frees up once none are left, rounding the minutes up", () => {
    expect(usageLabel({ limit: 30, remaining: 0, resets_in_secs: 720 })).toBe("Limit reached. Next question in 12 min");
    expect(usageLabel({ limit: 30, remaining: 0, resets_in_secs: 661 })).toBe("Limit reached. Next question in 12 min");
  });

  it("says 1 min for less than a minute", () => {
    expect(usageLabel({ limit: 30, remaining: 0, resets_in_secs: 5 })).toBe("Limit reached. Next question in 1 min");
  });

  it("shows nothing for the owner, or before usage is known", () => {
    expect(usageLabel({ limit: null, remaining: null, resets_in_secs: null })).toBe("");
    expect(usageLabel(null)).toBe("");
  });
});

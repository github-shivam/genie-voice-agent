import { describe, expect, it } from "vitest";
import { actionStatus, secondsLeft } from "./actions.js";

const NOW = 1_000_000_000; // ms
const ACTION = { id: "a1", number: "INC0010002", expires_at: NOW / 1000 + 60 };
const proposal = { id: 1, role: "assistant", pendingAction: ACTION };

describe("actionStatus", () => {
  it("has no state for an answer without a change", () => {
    expect(actionStatus({ id: 1, role: "assistant" }, [], NOW)).toBe(null);
  });

  it("is pending until it expires", () => {
    expect(actionStatus(proposal, [proposal], NOW)).toBe("pending");
    expect(actionStatus(proposal, [proposal], ACTION.expires_at * 1000)).toBe("expired");
  });

  it("follows the buttons", () => {
    for (const outcome of ["working", "confirmed", "cancelled"]) {
      const m = { ...proposal, actionOutcome: outcome };
      expect(actionStatus(m, [m], NOW)).toBe(outcome);
    }
  });

  it("is closed once a later answer comes without it", () => {
    const later = { id: 3, role: "assistant", text: "Done." };
    expect(actionStatus(proposal, [proposal, { id: 2, role: "user" }, later], NOW)).toBe("closed");
  });

  it("is replaced by a newer change, and carried when the same change is shown again", () => {
    const newer = { id: 3, role: "assistant", pendingAction: { ...ACTION, id: "a2" } };
    expect(actionStatus(proposal, [proposal, newer], NOW)).toBe("replaced");
    const again = { id: 3, role: "assistant", pendingAction: ACTION };
    expect(actionStatus(proposal, [proposal, again], NOW)).toBe("carried");
    expect(actionStatus(again, [proposal, again], NOW)).toBe("pending");
  });

  it("ignores later questions that have no answer yet", () => {
    expect(actionStatus(proposal, [proposal, { id: 2, role: "user", text: "yes" }], NOW)).toBe("pending");
  });
});

describe("secondsLeft", () => {
  it("counts down in whole seconds and stops at zero", () => {
    expect(secondsLeft(ACTION, NOW)).toBe(60);
    expect(secondsLeft(ACTION, NOW + 59_500)).toBe(1);
    expect(secondsLeft(ACTION, NOW + 90_000)).toBe(0);
  });
});

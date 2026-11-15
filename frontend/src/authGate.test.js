import { describe, expect, it } from "vitest";
import { canDismissSignIn, guestsAllowed, needsSignIn, trySignOut } from "./authGate.js";

const user = { name: "Shivam", username: "shivam.p" };

describe("needsSignIn", () => {
  it("never asks someone who is signed in", () => {
    for (const required of [false, true]) {
      for (const guestChosen of [false, true]) {
        expect(needsSignIn({ user, required, guestChosen })).toBe(false);
      }
    }
  });

  it("offers the card to a first-time visitor when sign-in is optional", () => {
    expect(needsSignIn({ user: null, required: false, guestChosen: false })).toBe(true);
  });

  it("lets a remembered guest straight into the chat when sign-in is optional", () => {
    expect(needsSignIn({ user: null, required: false, guestChosen: true })).toBe(false);
  });

  it("always starts at the card when sign-in is required, whatever was remembered", () => {
    expect(needsSignIn({ user: null, required: true, guestChosen: false })).toBe(true);
    expect(needsSignIn({ user: null, required: true, guestChosen: true })).toBe(true);
  });
});

describe("guestsAllowed", () => {
  it("is the opposite of required", () => {
    expect(guestsAllowed(false)).toBe(true);
    expect(guestsAllowed(true)).toBe(false);
  });
});

describe("canDismissSignIn", () => {
  it("lets the card be closed when there is a chat to go back to", () => {
    expect(canDismissSignIn({ user, required: true, guestChosen: false })).toBe(true);
    expect(canDismissSignIn({ user: null, required: false, guestChosen: true })).toBe(true);
  });

  it("does not let a first-time visitor, or anyone when sign-in is required, close it", () => {
    expect(canDismissSignIn({ user: null, required: false, guestChosen: false })).toBe(false);
    expect(canDismissSignIn({ user: null, required: true, guestChosen: true })).toBe(false);
    expect(canDismissSignIn({ user: null, required: true, guestChosen: false })).toBe(false);
  });
});
describe("trySignOut", () => {
  it("reports success once the server has ended the session", async () => {
    expect(await trySignOut(async () => ({ ok: true }))).toBe(null);
  });
  it("says the person is still signed in when the request is lost", async () => {
    const message = await trySignOut(async () => {
      throw new TypeError("Failed to fetch");
    });
    expect(message).toBe("Sign-out failed, so you are still signed in. Please try again.");
  });
  it("includes the server's reason when the server refuses", async () => {
    const message = await trySignOut(async () => {
      throw Object.assign(new Error("Too many requests."), { status: 429 });
    });
    expect(message).toBe("Sign-out failed, so you are still signed in. Too many requests. Please try again.");
  });
});

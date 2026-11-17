import { describe, expect, it } from "vitest";
import { trySignOut } from "./authGate.js";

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

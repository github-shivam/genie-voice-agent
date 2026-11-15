import { describe, expect, it } from "vitest";
import { menuStep } from "./menuKeys.js";

describe("menuStep", () => {
  it("moves down and wraps from the last item to the first", () => {
    expect(menuStep(0, "ArrowDown", 3)).toBe(1);
    expect(menuStep(2, "ArrowDown", 3)).toBe(0);
  });

  it("moves up and wraps from the first item to the last", () => {
    expect(menuStep(2, "ArrowUp", 3)).toBe(1);
    expect(menuStep(0, "ArrowUp", 3)).toBe(2);
  });

  it("starts at the first item going down and the last going up when nothing has focus", () => {
    expect(menuStep(-1, "ArrowDown", 2)).toBe(0);
    expect(menuStep(-1, "ArrowUp", 2)).toBe(1);
  });

  it("jumps to the ends with Home and End", () => {
    expect(menuStep(1, "Home", 4)).toBe(0);
    expect(menuStep(1, "End", 4)).toBe(3);
  });

  it("stays put on a menu with a single item", () => {
    expect(menuStep(0, "ArrowDown", 1)).toBe(0);
    expect(menuStep(0, "ArrowUp", 1)).toBe(0);
  });

  it("ignores keys it does not handle, and an empty menu", () => {
    expect(menuStep(0, "a", 3)).toBeNull();
    expect(menuStep(0, "Tab", 3)).toBeNull();
    expect(menuStep(-1, "ArrowDown", 0)).toBeNull();
  });
});

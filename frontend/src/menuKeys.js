// Keyboard movement inside a menu: which item gets focus after `key`, given the one that has it now
// (`index`, or -1 when none has) and how many there are. Up and down wrap around, Home and End jump.
// Returns null for keys the menu does not handle, so the caller leaves them alone.
export function menuStep(index, key, count) {
  if (count <= 0) return null;
  switch (key) {
    case "ArrowDown":
      return index < 0 ? 0 : (index + 1) % count;
    case "ArrowUp":
      return index < 0 ? count - 1 : (index - 1 + count) % count;
    case "Home":
      return 0;
    case "End":
      return count - 1;
    default:
      return null;
  }
}

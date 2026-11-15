const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

// Whether `text` says `name` as a whole word, ignoring case. The backend decides when to use the
// name; the app only needs to notice when it was said, to count questions since then.
export function mentionsName(text, name) {
  if (!text || !name) return false;
  return new RegExp(`(?<![\\p{L}\\p{N}_])${escape(name)}(?![\\p{L}\\p{N}_])`, "iu").test(text);
}

const HISTORY_TURNS = 6;
const HISTORY_CHARS = 600;

// Added to an answer the person talked over, so the model knows the rest was never heard. It goes
// after the length cut, so it is never cut off (the backend keeps it too, see conversation.py).
export const INTERRUPTED_NOTE = "\n[The user interrupted this answer while it was being spoken.]";

// The last few finished turns for the backend, so follow-ups such as "tell me more" work.
// `cutId` is an answer that is being cut off by the question this history is for.
export function chatHistory(messages, cutId = null) {
  return messages
    .filter((m) => (m.role === "user" || m.role === "assistant") && m.text?.trim())
    .slice(-HISTORY_TURNS)
    .map((m) => {
      const text = m.text.trim().slice(0, HISTORY_CHARS);
      const cut = m.role === "assistant" && (m.interrupted || m.id === cutId);
      return { role: m.role, text: cut ? text + INTERRUPTED_NOTE : text };
    });
}

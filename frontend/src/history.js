import { newRequestId } from "./api.js";
import { HISTORY_SEND_MAX_CHARS, HISTORY_SEND_TURNS } from "./config.js";

// Added to an answer the person talked over, so the model knows the rest was never heard. It goes
// after the length cut, so it is never cut off (the backend keeps it too, see conversation.py).
export const INTERRUPTED_NOTE = "\n[The user interrupted this answer while it was being spoken.]";

// Message ids only count up within this page, so each turn's id is sent after one made for the page.
// The backend finds its summary of the turns up to a message by that id, after the oldest turns have
// dropped out of what is sent (summary.py).
const PAGE_ID = newRequestId();

// Message ids to leave out of the history sent with a new request, when `current` is the turn it
// abandons: the question it replaces (`replaces`, a merge only), and the part of `current`'s answer
// that has already arrived if that turn is still being answered. The aborted turn removes that
// partial answer from the chat, but only after this history has gone out. A finished answer stays.
export function abandonedIds(current, { replaces = null, inProgress = false } = {}) {
  const ids = [];
  if (replaces !== null) ids.push(replaces);
  if (current && inProgress && current.answerMsgId != null) ids.push(current.answerMsgId);
  return ids;
}

// The recent finished turns for the backend, so follow-ups such as "tell me more" work. The backend
// owns the budget (HISTORY_TOKEN_BUDGET) and trims them; this sends enough of them, within the
// lengths it accepts. An answer spoken in voice mode also carries what was said aloud (`spoken`) and
// whether a longer written answer was shown (`detail`), so the backend can show the models what the
// person actually heard. `cutId` is an answer that is being cut off by the question this history is
// for.
export function chatHistory(messages, cutId = null) {
  return messages
    .filter((m) => (m.role === "user" || m.role === "assistant") && m.text?.trim())
    .slice(-HISTORY_SEND_TURNS)
    .map((m) => {
      const cut = m.role === "assistant" && (m.interrupted || m.id === cutId);
      const note = cut ? INTERRUPTED_NOTE : "";
      const room = HISTORY_SEND_MAX_CHARS - note.length;
      const text = m.text.trim();
      const turn = { id: `${PAGE_ID}-${m.id}`, role: m.role, text: text.slice(0, room) + note };
      const spoken = m.role === "assistant" && m.voice ? m.spoken?.trim() : "";
      if (spoken) {
        turn.spoken = spoken.slice(0, room) + note;
        turn.detail = spoken !== text;
      }
      return turn;
    });
}

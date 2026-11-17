// A change to an incident that Genie proposed (`pending_action` on an answer). It is written only
// when the person confirms it, by answering Genie or with the Confirm button, and only while it is
// still waiting. The card shows exactly what will be written; this decides what state it is in.

// The state of the change shown on message `message`, among all `messages`, at `now` (ms):
//   "working"    a button was pressed and the backend has not answered yet
//   "confirmed"  written after the Confirm button
//   "cancelled"  dropped after the Cancel button
//   "replaced"   a later answer shows a newer change, which replaces this one
//   "closed"     a later answer came without it: it was confirmed, cancelled or expired there
//   "expired"    nobody answered in time
//   "pending"    waiting for the person: the buttons work
// A later answer that shows the same change again leaves it "pending" there, and "carried" here,
// so only the newest copy has buttons.
export function actionStatus(message, messages, now = Date.now()) {
  const action = message.pendingAction;
  if (!action) return null;
  if (message.actionOutcome) return message.actionOutcome;
  const later = messages.filter((m) => m.role === "assistant" && m.id > message.id);
  if (later.length) {
    const newest = later[later.length - 1].pendingAction;
    if (!newest) return "closed";
    return newest.id === action.id ? "carried" : "replaced";
  }
  return now >= action.expires_at * 1000 ? "expired" : "pending";
}

// Whole seconds until the change can no longer be confirmed, never below zero.
export function secondsLeft(action, now = Date.now()) {
  return Math.max(0, Math.ceil(action.expires_at - now / 1000));
}

export const STATUS_TEXT = {
  working: "Saving…",
  confirmed: "Done. The change was written.",
  cancelled: "Cancelled. Nothing was written.",
  replaced: "Replaced by a newer change below.",
  carried: "Still waiting for your confirmation below.",
  closed: "No longer waiting for confirmation.",
  expired: "Expired. Nothing was written.",
};

// The frontend's settings, read from frontend/.env (VITE_*) when the dev server starts or the app is
// built. Each default here is the one documented in frontend/.env.example and the README; the
// backend's settings (end-of-turn detection among them) come from backend/.env instead.

const env = import.meta.env;

function number(name, fallback) {
  const value = Number(env[name]);
  return env[name] !== undefined && env[name] !== "" && Number.isFinite(value) ? value : fallback;
}

function text(name, fallback) {
  return typeof env[name] === "string" && env[name].trim() ? env[name].trim() : fallback;
}

// When the person pauses mid-sentence and goes on talking, the two halves are merged into one
// question if the second arrives within this many ms of the first being sent and before any of the
// answer has been heard. 0 turns merging off.
export const CONTINUATION_WINDOW_MS = number("VITE_VOICE_CONTINUATION_WINDOW_MS", 3000);

// Something said while Genie is working, too late to merge and with VITE_VOICE_BARGE_IN off, is
// kept and asked as soon as the current answer has finished playing. At most this many are kept;
// more speech is added to the last one. 0 = ignore it, as before.
export const VOICE_QUEUE_SIZE = number("VITE_VOICE_QUEUE_SIZE", 1);

// How many recent turns are sent with each question. The backend decides how much of them the
// models see (its HISTORY_TOKEN_BUDGET), so this only needs to be enough; the backend accepts 40.
export const HISTORY_SEND_TURNS = number("VITE_HISTORY_SEND_TURNS", 20);
// Each turn's text is sent up to this many characters, the most the backend accepts.
export const HISTORY_SEND_MAX_CHARS = number("VITE_HISTORY_SEND_MAX_CHARS", 4000);

// The caption shown while such a question waits its turn.
export const VOICE_QUEUED_CAPTION = text("VITE_VOICE_QUEUED_CAPTION", "Got it, I'll answer that next.");

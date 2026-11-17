async function describe(res, fallback) {
  try {
    const { detail } = await res.json();
    if (typeof detail === "string" && detail) return new Error(detail);
    // FastAPI validation errors arrive as a list of { loc, msg }.
    if (Array.isArray(detail) && detail.length) {
      return new Error(detail.map((d) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("; "));
    }
  } catch {
    // not JSON
  }
  return new Error(fallback);
}

let unauthorizedHandler = null;

// Called when the server turns a request away because nobody is signed in (the session ended).
export function onUnauthorized(handler) {
  unauthorizedHandler = handler;
}

async function failure(res, fallback) {
  const error = await describe(res, fallback);
  error.status = res.status;
  // A wrong password on the sign-in form is also a 401, but that one is shown in the form.
  if (res.status === 401 && !res.url.includes("/api/auth/")) unauthorizedHandler?.();
  return error;
}

// Accounts. Only the owner and tester accounts exist; `authMe()` resolves with null when nobody
// is signed in.
export async function authMe() {
  const res = await fetch("/api/auth/me");
  if (!res.ok) throw await failure(res, "Could not check sign-in");
  return res.json();
}

// How many questions the signed-in account has left this hour:
// { limit, remaining, resets_in_secs }, all null for the owner (no limit).
export async function usage() {
  const res = await fetch("/api/auth/usage");
  if (!res.ok) throw await failure(res, "Could not check how many questions are left");
  return res.json();
}

async function authPost(path, body, fallback) {
  const res = await fetch(`/api/auth/${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw await failure(res, fallback);
  return res.json();
}

export const login = (fields) => authPost("login", fields, "Could not sign in");
export const logout = () => authPost("logout", null, "Could not sign out");

// What Genie says when a voice conversation opens, for the browser's local hour.
export async function greeting(hour, signal) {
  const res = await fetch(`/api/greeting?hour=${hour}`, { signal });
  if (!res.ok) throw await failure(res, "Could not get a greeting");
  return (await res.json()).text;
}

export async function stt(blob) {
  const form = new FormData();
  const ext = blob.type.includes("mp4") ? "mp4" : "webm";
  form.append("file", blob, `speech.${ext}`);
  const res = await fetch("/api/stt", { method: "POST", body: form });
  if (!res.ok) throw await failure(res, "Could not transcribe audio");
  return (await res.json()).transcript;
}

// Short-lived token for the browser's realtime speech-to-text connection.
export async function sttToken() {
  const res = await fetch("/api/stt/token", { method: "POST" });
  if (!res.ok) throw await failure(res, "Could not start voice input");
  return res.json();
}

// Has the person finished speaking? `partial` is what has been heard of the turn so far and
// `history` the earlier turns. Resolves with { probability, wait_ms, source }: how long a pause to
// wait for before sending the turn. Never needs retrying: the backend answers with its fixed pause
// when its model is off or slow.
export async function endOfTurn(partial, history, signal) {
  const res = await fetch("/api/voice/end-of-turn", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ partial, history }),
    signal,
  });
  if (!res.ok) throw await failure(res, "Could not check the end of the turn");
  return res.json();
}

// Something said while Genie works on `previous`: does it go on with that question, ask a new one or
// cancel it? Resolves with { relation: "continuation" | "new_question" | "cancel", source }. The
// backend answers "new_question" when its model is off or slow.
export async function voiceRelation(previous, utterance, history, signal) {
  const res = await fetch("/api/voice/relation", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ previous, utterance, history }),
    signal,
  });
  if (!res.ok) throw await failure(res, "Could not tell what that meant");
  return res.json();
}

// A new id for a chat request.
export function newRequestId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return `r${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

// Asks a question and reports the answer while the model writes it.
//
// `incidentContext` is the incident number from the previous answer, so a follow-up such
// as "is it resolved?" is about the same incident. `history` is the earlier turns as
// [{ role: "user" | "assistant", text }], oldest first, so "tell me more" makes sense.
//
// `onSpoken(text)` fires once with the full text to read aloud, usually well before the answer is
// finished, and `onAnswer(piece)` fires for each new piece of the written answer. Resolves with the
// final response (the same shape as the backend's /api/chat) once everything has arrived.
//
// With `voice` the backend's talking agent may also call `onSay(kind, text)` with a short line
// to speak while the answer is prepared (kind "ack", "progress" or "waiting"), or, for small
// talk, "chat". It never fires after the answer has started. Aborting `signal` rejects with an
// AbortError.
//
// When the backend streams the spoken answer sentence by sentence (SPOKEN_SENTENCE_STREAMING, voice
// requests only), `onSpokenPart(sentence)` fires for each one instead of `onSpoken`, and the final
// response's `spoken` is exactly those sentences joined with a space.
//
// `sinceName` is how many questions ago Genie last used the person's name, and `localHour` the
// browser's hour (0 to 23); the backend uses them to decide when a name or "good morning" fits.
//
// `requestId` names this request. `continues` is the id of an earlier request this one replaces
// because the person kept talking after a pause (its question is the first part of this one); the
// backend then does not count the earlier one against the hourly limit, if it was abandoned before
// anything was answered.
export async function chatStream(
  message,
  incidentContext,
  history,
  { voice, signal, sinceName, localHour, requestId, continues, onSay, onSpoken, onSpokenPart, onAnswer },
) {
  const res = await fetch("/api/chat/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      message,
      incident_context: incidentContext || null,
      history,
      voice: !!voice,
      since_name: sinceName,
      local_hour: localHour,
      request_id: requestId || null,
      continues: continues || null,
    }),
    signal,
  });
  if (!res.ok) throw await failure(res, "Could not get an answer");

  let final = null;
  function handle(line) {
    if (!line.trim()) return;
    const event = JSON.parse(line);
    if (event.type === "say") onSay?.(event.kind, event.text);
    else if (event.type === "spoken") onSpoken(event.text);
    else if (event.type === "spoken_part") onSpokenPart?.(event.text);
    else if (event.type === "answer") onAnswer(event.text);
    else if (event.type === "done") final = event.response;
    else if (event.type === "error") throw new Error(event.message);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let pending = "";
  for (;;) {
    const { done, value } = await reader.read();
    pending += decoder.decode(value, { stream: !done });
    let newline;
    while ((newline = pending.indexOf("\n")) >= 0) {
      handle(pending.slice(0, newline));
      pending = pending.slice(newline + 1);
    }
    if (done) break;
  }
  handle(pending);
  if (!final) throw new Error("The answer was cut off. Please try again.");
  return final;
}

// The Confirm and Cancel buttons of a change Genie proposed (backend/app/actions.py). Confirming
// writes exactly the change shown and resolves with Genie's report of it (the shape of
// /api/chat's response). Both reject with `status` 404 once the change has expired or was handled.
export async function confirmAction(id) {
  const res = await fetch(`/api/actions/${encodeURIComponent(id)}/confirm`, { method: "POST" });
  if (!res.ok) throw await failure(res, "Could not make the change");
  return res.json();
}

export async function cancelAction(id) {
  const res = await fetch(`/api/actions/${encodeURIComponent(id)}/cancel`, { method: "POST" });
  if (!res.ok) throw await failure(res, "Could not cancel the change");
  return res.json();
}

// Local incident editor (backend/app/admin.py). Writes straight to the DynamoDB tables.
async function admin(path, fallback, method = "GET", body) {
  const res = await fetch(`/api/admin${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw await failure(res, fallback);
  return res.json();
}

export const adminStatus = () => admin("/status", "Could not reach the backend");
export const adminIncidents = () => admin("/incidents", "Could not load incidents");
export const adminIncident = (number) => admin(`/incidents/${number}`, "Could not load the incident");
export const adminUpdate = (number, changes) =>
  admin(`/incidents/${number}`, "Could not save the incident", "PATCH", changes);
export const adminAddNote = (number, note) =>
  admin(`/incidents/${number}/notes`, "Could not add the note", "POST", note);

function nextUpdateEnd(sourceBuffer) {
  return new Promise((resolve) =>
    sourceBuffer.addEventListener("updateend", resolve, { once: true }),
  );
}

// Starts fetching speech and returns { audio, cached, abort, spokenText } as soon as the response
// headers arrive. `spokenText` is what was really synthesized (numbers, abbreviations and URLs
// expanded to words by the backend), which is what the microphone hears when Genie's voice leaks
// into it; it falls back to `text` if the header is missing. `audio` can be played immediately: where MediaSource supports MP3 it
// plays while bytes are still downloading, otherwise it plays once fully downloaded.
// `cached` resolves with an object URL of the complete clip for cheap replays.
export async function ttsStream(text) {
  const controller = new AbortController();
  const res = await fetch("/api/tts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
    signal: controller.signal,
  });
  if (!res.ok) throw await failure(res, "Could not generate audio");

  const abort = () => controller.abort();
  let spokenText = text;
  try {
    spokenText = decodeURIComponent(res.headers.get("X-Spoken-Text") || "") || text;
  } catch {
    // a malformed header: the raw text is the best guess
  }
  const canStream = res.body && window.MediaSource?.isTypeSupported("audio/mpeg");
  if (!canStream) {
    const url = URL.createObjectURL(await res.blob());
    return { audio: new Audio(url), cached: Promise.resolve(url), abort, spokenText };
  }

  const mediaSource = new MediaSource();
  const audio = new Audio(URL.createObjectURL(mediaSource));
  const cached = new Promise((resolve, reject) => {
    mediaSource.addEventListener(
      "sourceopen",
      async () => {
        const chunks = [];
        try {
          const sourceBuffer = mediaSource.addSourceBuffer("audio/mpeg");
          const reader = res.body.getReader();
          for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            chunks.push(value);
            sourceBuffer.appendBuffer(value);
            await nextUpdateEnd(sourceBuffer);
          }
          mediaSource.endOfStream();
          resolve(URL.createObjectURL(new Blob(chunks, { type: "audio/mpeg" })));
        } catch (e) {
          reject(e);
        }
      },
      { once: true },
    );
  });
  return { audio, cached, abort, spokenText };
}

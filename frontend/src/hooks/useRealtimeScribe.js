import { useEffect, useRef, useState } from "react";
import { sttToken } from "../api.js";
import { createEndOfTurn } from "../turnTaking.js";

// Scribe's own pause before it commits a turn, when the backend sends no turn-taking settings.
const DEFAULT_SILENCE_SECS = 0.8;
// How long to wait for the final transcript after the user taps stop.
const COMMIT_WAIT_MS = 3000;
// A transcript that repeats one already sent this recently is the late twin of a tap-to-send.
const DUPLICATE_WINDOW_MS = 5000;
// If the server keeps closing the session straight away, stop reconnecting instead of looping.
const RECONNECT_LIMIT = 3;
const RECONNECT_WINDOW_MS = 15_000;

const ERROR_MESSAGES = {
  auth_error: "Voice input could not be authorised. Please try again.",
  quota_exceeded: "Voice input quota has been used up.",
  rate_limited: "Voice input is busy. Please try again in a moment.",
  commit_throttled: "Voice input is busy. Please try again in a moment.",
  resource_exhausted: "Voice input is at capacity. Please try again shortly.",
  queue_overflow: "Voice input is at capacity. Please try again shortly.",
  insufficient_audio_activity: "No speech was heard, so the microphone was closed.",
};

function describeError(e) {
  return ERROR_MESSAGES[e?.message_type] || "Voice input failed. Please try again.";
}

const normalize = (text) => text.toLowerCase().replace(/\s+/g, " ").trim();

// Tokens are single-use and last 15 minutes. Fetching one and loading the SDK before the
// tap means the microphone opens straight away instead of after two round trips, which
// is when the first words used to get lost.
const TOKEN_MAX_AGE_MS = 10 * 60 * 1000;
let prefetched = null; // { at, promise }

export function prefetchScribe() {
  if (prefetched && Date.now() - prefetched.at < TOKEN_MAX_AGE_MS) return;
  const promise = Promise.all([sttToken(), import("@elevenlabs/client")]);
  promise.catch(() => {
    if (prefetched?.promise === promise) prefetched = null;
  });
  prefetched = { at: Date.now(), promise };
}

function takePrefetched() {
  prefetchScribe();
  const { promise } = prefetched;
  prefetched = null; // single-use
  return promise;
}

// Live speech-to-text over ElevenLabs realtime Scribe. One connection (and one microphone stream)
// lasts for the whole voice conversation: every committed transcript is one turn, and the
// connection stays open afterwards. Re-opening the microphone for each turn made the browser's
// echo cancellation start over every time, which is when Genie's own voice leaked in the most.
// The server's voice activity detection ends a turn after a pause; tapping stop ends it early.
//
//
// End of turn: when the backend has end-of-turn detection on (EOT_ENABLED, sent with the token),
// the turn is not ended by a fixed pause. Once the words stop changing, `predictEndOfTurn(text,
// signal)` asks the backend whether the person has finished, and the turn is committed after the
// pause that fits (short when finished, long mid-thought). Scribe's own pause detection is then set
// to the longest pause, as a backstop. If the backend is slow or fails, the fixed pause is used.
//
// onCommitted(text, { speechEndedAt }): the final transcript for a turn, and about when the person
//   stopped talking (when the words last changed), for timing.
// onFallback(): realtime could not start (token, microphone or connection problem
//   before any audio was sent); the caller should use the record-and-upload path.
// onError(message, recoverable): the connection was lost or a turn failed. `recoverable` is true
//   when simply listening again is fine; an empty message then means "reconnect without a notice".
export function useRealtimeScribe({ onCommitted, onFallback, onError, predictEndOfTurn }) {
  const [listening, setListening] = useState(false);
  const [partial, setPartial] = useState("");
  // False from the start until the server session is open and the mic is streaming.
  const [ready, setReady] = useState(false);
  const startingRef = useRef(false);
  const connRef = useRef(null);
  const partialRef = useRef("");
  const timerRef = useRef(null);
  const audioStartedRef = useRef(false);
  const attemptRef = useRef(0); // bumped by every start and cancel, so a stale start gives up
  const lastSentRef = useRef({ text: "", at: 0 });
  const closesRef = useRef([]); // when the server last ended the session, to spot a reconnect loop
  const endOfTurnRef = useRef(null); // decides when to commit, when end-of-turn detection is on
  const turnTakingRef = useRef(null); // the backend's turn-taking settings, from the token
  const changedAtRef = useRef(0); // when the partial transcript last changed
  const handlers = useRef({});
  handlers.current = { onCommitted, onFallback, onError, predictEndOfTurn };

  function clearPartial() {
    partialRef.current = "";
    setPartial("");
  }

  function teardown() {
    clearTimeout(timerRef.current);
    timerRef.current = null;
    endOfTurnRef.current?.reset();
    endOfTurnRef.current = null;
    const conn = connRef.current;
    connRef.current = null;
    try {
      conn?.close();
    } catch {
      // already closed
    }
    clearPartial();
    setReady(false);
    setListening(false);
  }

  // A turn's text goes to the caller. The connection stays open.
  function deliver(text) {
    clearTimeout(timerRef.current);
    timerRef.current = null;
    endOfTurnRef.current?.reset();
    const speechEndedAt = changedAtRef.current || Date.now();
    clearPartial();
    if (!text) return;
    lastSentRef.current = { text: normalize(text), at: Date.now() };
    handlers.current.onCommitted(text, { speechEndedAt });
  }

  function fail(e) {
    if (!connRef.current) return;
    teardown();
    if (e?.message_type === "session_time_limit_exceeded") {
      // A long conversation simply outlives one Scribe session: reconnect without bothering anyone.
      handlers.current.onError("", true);
    } else if (audioStartedRef.current) {
      handlers.current.onError(describeError(e), false, e?.message_type);
    } else {
      handlers.current.onFallback();
    }
  }

  // The server ended the session without an error (for example a long-idle connection).
  function closedByServer() {
    const now = Date.now();
    closesRef.current = [...closesRef.current.filter((t) => now - t < RECONNECT_WINDOW_MS), now];
    teardown();
    if (!audioStartedRef.current) return handlers.current.onFallback();
    if (closesRef.current.length >= RECONNECT_LIMIT) {
      closesRef.current = [];
      return handlers.current.onError("Voice input keeps disconnecting. Please try again.");
    }
    handlers.current.onError("", true);
  }

  async function start() {
    if (connRef.current || startingRef.current) return;
    startingRef.current = true;
    audioStartedRef.current = false;
    const attempt = ++attemptRef.current;
    setListening(true); // immediate feedback; `ready` flips once the mic is live
    let loaded;
    try {
      loaded = await takePrefetched();
    } catch (e) {
      startingRef.current = false;
      setListening(false);
      throw e;
    }
    startingRef.current = false;
    if (attemptRef.current !== attempt) return; // cancelled while the token was loading
    const [{ token, language_code, keyterms, turn_taking }, { CommitStrategy, RealtimeEvents, Scribe }] =
      loaded;

    try {
      connect(token, language_code, keyterms, turn_taking, { CommitStrategy, RealtimeEvents, Scribe });
    } catch (e) {
      // Connecting can throw at once (no microphone API, a bad option). Undo `listening` and any
      // half-open connection, so the caller's fallback to record-and-upload can start.
      teardown();
      throw e;
    }
  }

  function connect(token, language_code, keyterms, turnTaking, { CommitStrategy, RealtimeEvents, Scribe }) {
    turnTakingRef.current = turnTaking || null;
    const semantic = !!(turnTaking?.enabled && handlers.current.predictEndOfTurn);
    const silenceSecs = turnTaking
      ? (semantic ? turnTaking.max_silence_ms : turnTaking.fallback_silence_ms) / 1000
      : DEFAULT_SILENCE_SECS;
    const conn = Scribe.connect({
      token,
      modelId: "scribe_v2_realtime",
      commitStrategy: CommitStrategy.VAD,
      // The pause before Scribe commits a turn by itself; this is added to every reply. With
      // end-of-turn detection it is only the backstop, and turns are committed by `endOfTurn`.
      vadSilenceThresholdSecs: silenceSecs,
      languageCode: language_code || undefined,
      keyterms: keyterms?.length ? keyterms : undefined,
      noVerbatim: true,
      microphone: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    connRef.current = conn;
    console.info(
      `[voice] microphone and Scribe session opened (${semantic ? "semantic end of turn" : "fixed pause"})`,
    );
    endOfTurnRef.current = semantic
      ? createEndOfTurn({
          predict: (text, signal) => handlers.current.predictEndOfTurn(text, signal),
          commit: () => {
            if (connRef.current !== conn) return;
            try {
              conn.commit();
            } catch {
              // the connection is closing; Scribe's own pause detection or the next turn takes over
            }
          },
          stableMs: turnTaking.stable_ms,
          timeoutMs: turnTaking.timeout_ms,
          fallbackMs: turnTaking.fallback_silence_ms,
          onDecision: ({ waitMs, source, tookMs }) =>
            console.info(`[voice] end of turn: wait ${waitMs} ms (${source}, decided in ${tookMs} ms)`),
        })
      : null;

    conn.on(RealtimeEvents.SESSION_STARTED, () => setReady(true));
    conn.on(RealtimeEvents.AUDIO_STARTED, () => {
      audioStartedRef.current = true;
    });
    conn.on(RealtimeEvents.PARTIAL_TRANSCRIPT, (m) => {
      if (m.text !== partialRef.current) changedAtRef.current = Date.now();
      partialRef.current = m.text;
      setPartial(m.text);
      endOfTurnRef.current?.partial(m.text);
    });
    conn.on(RealtimeEvents.COMMITTED_TRANSCRIPT, (m) => {
      const text = m.text.trim();
      const last = lastSentRef.current;
      // The same words arriving again right after a tap-to-send already went out are not a new turn.
      if (text && normalize(text) === last.text && Date.now() - last.at < DUPLICATE_WINDOW_MS) {
        endOfTurnRef.current?.reset();
        clearPartial();
        return;
      }
      deliver(text);
    });
    conn.on(RealtimeEvents.ERROR, fail);
    conn.on(RealtimeEvents.CLOSE, () => {
      if (connRef.current === conn) closedByServer();
    });
  }

  // User tapped stop ("send now"): ask for the transcript. It arrives through the normal committed
  // handler; if it does not come in time, use what was heard so far. The connection stays open.
  function stop() {
    const conn = connRef.current;
    if (!conn) return;
    const settle = () => {
      timerRef.current = null;
      if (connRef.current !== conn) return;
      const text = partialRef.current.trim();
      if (text) return deliver(text);
      handlers.current.onError("No speech detected. Please try again.", true);
    };
    clearTimeout(timerRef.current);
    try {
      conn.commit();
    } catch {
      settle();
      return;
    }
    timerRef.current = setTimeout(settle, COMMIT_WAIT_MS);
  }

  // Stop sending microphone audio without closing the connection (see VITE_VOICE_INTERRUPT=false).
  function setMicMuted(muted) {
    const conn = connRef.current;
    try {
      if (muted) conn?.mute();
      else conn?.unmute();
    } catch {
      // the microphone is not live yet
    }
  }

  // The live microphone track, so voice-activity detection can listen to the same stream.
  function micTrack() {
    return connRef.current?._mediaStreamTrack || null;
  }

  // Close the microphone and throw away whatever was heard, without asking for a transcript.
  function cancel() {
    attemptRef.current++;
    teardown();
  }

  useEffect(() => () => teardown(), []);

  // The backend's turn-taking settings for this session ({ relation_enabled, relation_timeout_ms,
  // ... }), or null before a session has started.
  const turnTaking = () => turnTakingRef.current;

  return { listening, ready, partial, start, stop, cancel, setMicMuted, micTrack, turnTaking };
}

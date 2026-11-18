import { useEffect, useRef, useState } from "react";
import {
  adminStatus,
  authMe,
  cancelAction,
  chatStream,
  confirmAction,
  endOfTurn,
  voiceRelation,
  greeting,
  logout as apiLogout,
  newRequestId,
  onUnauthorized,
  stt,
  usage as apiUsage,
} from "./api.js";
import AuthScreen from "./components/AuthScreen.jsx";
import Composer from "./components/Composer.jsx";
import IncidentAdmin from "./components/IncidentAdmin.jsx";
import MessageBubble from "./components/MessageBubble.jsx";
import UserMenu from "./components/UserMenu.jsx";
import VoiceOverlay from "./components/VoiceOverlay.jsx";
import { prefetchScribe, useRealtimeScribe } from "./hooks/useRealtimeScribe.js";
import { useMediaQuery } from "./hooks/useMediaQuery.js";
import { useRecorder } from "./hooks/useRecorder.js";
import { useSpeechQueue } from "./hooks/useSpeechQueue.js";
import { prefetchVoiceActivity, useVoiceActivity } from "./hooks/useVoiceActivity.js";
import { actionStatus } from "./actions.js";
import { trySignOut } from "./authGate.js";
import { hasWords, isEchoOfPlayback } from "./echo.js";
import { CONTINUATION_WINDOW_MS, VOICE_QUEUE_SIZE, VOICE_QUEUED_CAPTION } from "./config.js";
import { abandonedIds, chatHistory } from "./history.js";
import { mentionsName } from "./personalize.js";
import { actOnRelation, holdUtterance, mergeQuestions, routeUtterance } from "./turnTaking.js";
import { usageLabel } from "./usage.js";

let nextId = 1;

const GREETING_WAIT_MS = 2500; // a slow greeting is skipped rather than keeping the mic closed
const GREETING_COOLDOWN_MS = 60_000; // no new greeting if voice mode was just closed
const USAGE_POLL_MS = 60_000; // how often to check again while the tester has no questions left

// Browsers that once chose "Continue as guest" (no longer offered) still hold that choice.
function forgetOldGuestChoice() {
  try {
    localStorage.removeItem("genie.guest");
  } catch {
    // storage unavailable: nothing to forget
  }
}

// Keep the microphone open while an answer is being prepared, so the person can change their
// question mid-wait. Off by default: it relies on the browser's echo cancellation keeping
// Genie's own voice out of the transcript, which needs testing on the target devices first.
// Enable with VITE_VOICE_BARGE_IN=true in frontend/.env.
const BARGE_IN = import.meta.env.VITE_VOICE_BARGE_IN === "true";

// Keep the microphone open while Genie is speaking, so starting to talk interrupts it. On by
// default; set VITE_VOICE_INTERRUPT=false in frontend/.env to go back to tap-the-orb only. Genie's
// own voice is told apart from yours by echo cancellation plus a check of what it just said
// (echo.js), but a headset is still the safest on a laptop's speakers.
const INTERRUPT = import.meta.env.VITE_VOICE_INTERRUPT !== "false";

// Ducking: when the voice-activity detector hears the person while Genie speaks, Genie gets quieter
// at once; a transcript that is not Genie's echo then confirms the interruption and stops it. With
// no confirmation within CONFIRM_MS (a cough, an echo) the volume comes back and Genie carries on.
const DUCK_AFTER_MS = 300; // a clip's first moments are ignored: the echo canceller needs a beat
const CONFIRM_MS = 700;
// After the person has cut Genie off, what they say next is their question even while the previous
// one is still being prepared (without VITE_VOICE_BARGE_IN it would be ignored). Their words are
// only transcribed once they have finished, so the window must outlast a sentence.
const YIELD_WINDOW_MS = 15_000;

const SPLIT_QUERY = "(min-width: 900px)";

const CAPTIONS_KEY = "genie.captions";

function loadCaptions() {
  try {
    return localStorage.getItem(CAPTIONS_KEY) !== "off";
  } catch {
    return true;
  }
}

const EXAMPLES = [
  "Which P1 incidents are active?",
  "What's the latest on the payments outage?",
  "Is the order sync problem resolved or still in progress?",
];

export default function App() {
  const [messages, setMessages] = useState([]);
  const [status, setStatus] = useState(""); // "", "Transcribing…", "Thinking…"
  const [streaming, setStreaming] = useState(false); // an answer is still arriving
  const [muted, setMuted] = useState(false);
  const [view, setView] = useState("chat"); // "chat" or "admin"
  const [adminEnabled, setAdminEnabled] = useState(false);
  // Voice mode: a full-screen conversation that keeps listening after every answer.
  const [voiceOpen, setVoiceOpen] = useState(false);
  const [voiceHold, setVoiceHold] = useState(false); // mic turned off, so do not listen again
  const [voiceNotice, setVoiceNotice] = useState("");
  const [voiceFrom, setVoiceFrom] = useState(0); // first message id of the current session
  const [captions, setCaptions] = useState(loadCaptions);
  // `user` is { name, username }, or null when nobody is signed in: then the sign-in card is shown.
  const [user, setUser] = useState(null);
  const [authReady, setAuthReady] = useState(false);
  const [signOutError, setSignOutError] = useState(""); // the server did not end the session
  // Questions left this hour ({ limit, remaining, resets_in_secs }); limit is null for the owner.
  const [usage, setUsage] = useState(null);
  const [voiceGreeting, setVoiceGreeting] = useState(false); // the opening greeting is on its way
  // Realtime voice input could not start, so turns are recorded and uploaded instead. The mic is
  // then only opened when Genie is neither speaking nor working (it would record Genie itself).
  const [batchMode, setBatchMode] = useState(false);
  const userRef = useRef(null);
  const sessionLostRef = useRef(null); // what to do on a 401; set each render (onSessionLost)
  // Questions since Genie last said the person's name; the backend uses it to decide when a name
  // fits. Starts high so the first reply may use it.
  const sinceNameRef = useRef(99);
  const lastVoiceCloseRef = useRef(0);
  const greetingAudioRef = useRef(null); // { text, url }: the greeting's audio, kept for next time
  const greetingAbortRef = useRef(null);
  const mutedRef = useRef(false);
  const batchModeRef = useRef(false);
  const voiceOpenRef = useRef(false);
  const voiceHoldRef = useRef(false); // `voiceHold` for code that resumes after an await
  const voiceStartingRef = useRef(false);
  const abortChatRef = useRef(null); // cancels the request of the question being answered
  const turnRef = useRef(0); // which question is current; a superseded one must not touch state
  const busyRef = useRef(false);
  const incidentRef = useRef(null); // number of the incident discussed in the last answer
  const messagesRef = useRef([]); // latest messages, for callbacks created before a re-render
  const bottomRef = useRef(null);
  // On a wide screen voice mode shares the window with the chat (voice on the right half), so the
  // answers and incident cards stay visible while talking. On a narrow one it is full screen.
  const splitScreen = useMediaQuery(SPLIT_QUERY);
  const recorder = useRecorder();
  const speech = useSpeechQueue();
  const playingId = speech.playingId; // the message (or "talker") whose voice is playing
  const playingRef = useRef(null); // id of the clip being spoken, for callbacks made earlier
  const spokenRef = useRef([]); // what Genie said: { item, text, at }, `at` null while still being said
  const yieldedAtRef = useRef(0); // when the person last cut Genie off
  const duckTimerRef = useRef(null); // runs from "might be talking" until confirmed or dismissed
  const utteranceStartRef = useRef(null); // when the first words of what is being said were heard
  // The question being answered: { turn, question, userMsgId, requestId, voice, committedAt,
  // answerAudio, answerMsgId, answering }. While none of its answer has been heard, more speech can
  // be merged into it. `answering` stays true until its request has finished.
  const currentTurnRef = useRef(null);
  const heldRef = useRef([]); // said while Genie was busy: asked once the answer has finished
  // For the timing log: { turn, sentAt, speechEndedAt, firstAudio, answerAudio }.
  const timingRef = useRef(null);
  // Genie's own voice in a transcript is not the person. Only a clip that is playing, or ended just
  // now (echo.js ECHO_TAIL_MS), can be heard in the microphone. What counts is when the person began
  // talking: the transcript arrives later than the sound.
  const isEchoNow = (text, heardAt) =>
    isEchoOfPlayback(text, spokenRef.current, heardAt ?? utteranceStartRef.current ?? Date.now());
  const scribe = useRealtimeScribe({
    // The microphone stays open for the whole conversation, so what to do with a transcript is
    // decided here, from what Genie is doing, rather than by opening or closing the mic.
    onCommitted: (text, { speechEndedAt } = {}) => {
      const speaking = playingRef.current !== null;
      const heardAt = utteranceStartRef.current ?? Date.now();
      utteranceStartRef.current = null; // the next words start a new utterance
      if (!hasWords(text)) return;
      // Genie's own voice picked up while it was speaking is not a question.
      if (isEchoNow(text, heardAt)) return;
      if (speaking && !INTERRUPT) return; // tap the orb to interrupt instead
      const now = Date.now();
      const current = currentTurnRef.current;
      const route = routeUtterance({
        busy: busyRef.current,
        speaking,
        current,
        now,
        windowMs: CONTINUATION_WINDOW_MS,
        bargeIn: BARGE_IN,
        justCutIn: now - yieldedAtRef.current < YIELD_WINDOW_MS,
        queueSize: VOICE_QUEUE_SIZE,
        relationEnabled: !!scribe.turnTaking()?.relation_enabled,
      });
      if (route === "relation") {
        judgeRemark(current, text, speechEndedAt);
      } else if (route === "merge") {
        // They paused mid-thought and went on: ask both parts as one question instead.
        console.info(`[voice] merged a continuation ${now - current.committedAt} ms after the first part`);
        ask(mergeQuestions(current.question, text), {
          voice: true,
          speechEndedAt,
          continues: current.requestId,
          replaces: current.userMsgId,
        });
      } else if (route === "queue") {
        heldRef.current = holdUtterance(heldRef.current, text, VOICE_QUEUE_SIZE);
        console.info("[voice] heard while busy: kept to ask once the answer has finished");
        setVoiceNotice(VOICE_QUEUED_CAPTION);
      } else if (route === "ask") {
        ask(text, { voice: true, speechEndedAt });
      }
    },
    predictEndOfTurn: (text, signal) => endOfTurn(text, chatHistory(messagesRef.current), signal),
    onFallback: () => {
      // Realtime input cannot start: record and upload instead (see `batchMode`).
      batchModeRef.current = true;
      setBatchMode(true);
    },
    onError: (message, recoverable, reason) => {
      if (!voiceOpenRef.current) return message && add({ role: "error", text: message });
      if (!message) return; // a silent reconnect (the session simply ran its course)
      // Silence while Genie works or speaks is normal, not a reason to pause the conversation.
      const occupied = busyRef.current || playingRef.current !== null;
      if (occupied && (recoverable || reason === "insufficient_audio_activity")) return;
      setVoiceNotice(message);
      if (!recoverable) setVoiceHold(true); // do not reopen the mic on its own after a failure
    },
  });

  mutedRef.current = muted;
  playingRef.current = playingId;
  voiceOpenRef.current = voiceOpen;
  voiceHoldRef.current = voiceHold;
  messagesRef.current = messages;
  userRef.current = user;
  // Spoken answers are always played in voice mode; elsewhere "Mute voice" applies.
  const shouldSpeak = () => voiceOpenRef.current || !mutedRef.current;

  useEffect(() => {
    try {
      localStorage.setItem(CAPTIONS_KEY, captions ? "on" : "off");
    } catch {
      // storage unavailable: the choice just is not remembered
    }
  }, [captions]);

  // Keep the newest message in view by scrolling the chat list itself. scrollIntoView would also
  // scroll the page whenever anything made it taller than the window, leaving the chat blank.
  useEffect(() => {
    const list = bottomRef.current?.parentElement;
    list?.scrollTo({ top: list.scrollHeight, behavior: "smooth" });
  }, [messages, status]);

  // Warm up voice input so the first tap on the mic opens it immediately.
  useEffect(() => {
    prefetchScribe();
  }, []);

  // Voice mode is about to need the voice-activity model, so start loading it.
  useEffect(() => {
    if (voiceOpen && INTERRUPT) prefetchVoiceActivity();
  }, [voiceOpen]);

  // Who is signed in. Nobody (or a backend that cannot be reached) means the sign-in card, whose
  // form then shows any error.
  useEffect(() => {
    forgetOldGuestChoice();
    authMe()
      .then(setUser)
      .catch(() => {})
      .finally(() => setAuthReady(true));
    // A 401 means the session ended. Registered once, so it calls whatever this render's handler
    // is: an older one would see stale state (`recorder.recording`).
    onUnauthorized(() => sessionLostRef.current?.());
  }, []);

  // The tester's question counter. Fetched when someone signs in and after every question, and
  // once a minute while none are left, so the wait shown stays current. An answer for a previous
  // person is ignored.
  function refreshUsage() {
    const who = userRef.current?.username;
    if (!who) return;
    apiUsage()
      .then((u) => userRef.current?.username === who && setUsage(u))
      .catch(() => {}); // the counter just stays as it was
  }
  useEffect(() => {
    setUsage(null);
    refreshUsage();
  }, [user]);
  const outOfQuestions = usage?.limit != null && usage.remaining === 0;
  useEffect(() => {
    if (!outOfQuestions) return undefined;
    const timer = setInterval(refreshUsage, USAGE_POLL_MS);
    return () => clearInterval(timer);
  }, [outOfQuestions]);

  // The incident editor only exists when the backend has it switched on, for this machine, and for
  // someone signed in, so ask again whenever that person changes.
  useEffect(() => {
    if (!user) {
      setAdminEnabled(false);
      return undefined;
    }
    let current = true; // an answer for the previous person must not switch it on
    adminStatus()
      .then((s) => current && setAdminEnabled(s.enabled))
      .catch(() => current && setAdminEnabled(false));
    return () => {
      current = false;
    };
  }, [user]);

  // Leave the editor as soon as it is no longer allowed, e.g. the session ended.
  useEffect(() => {
    if (!adminEnabled) setView("chat");
  }, [adminEnabled]);

  const patch = (id, fields) =>
    setMessages((ms) => ms.map((m) => (m.id === id ? { ...m, ...fields } : m)));
  const add = (msg) => {
    const m = { id: nextId++, ...msg };
    setMessages((ms) => [...ms, m]);
    return m.id;
  };

  // The voice of a message. Its audio is kept (audioUrl) so replaying it costs nothing.
  const answerItem = (id, text, cachedUrl, cachedSpoken) => ({
    id,
    text,
    cachedUrl,
    cachedSpoken,
    kind: "answer",
    onCached: (url, spoken) => patch(id, { audioUrl: url, audioSpoken: spoken }),
    onError: (message) => patch(id, { audioError: message }),
  });
  const stopAudio = () => speech.stop();
  // Play a message's voice now, replacing whatever is playing (Play voice, replays).
  const speak = (id, text, cachedUrl, cachedSpoken) =>
    speech.playNow(answerItem(id, text, cachedUrl, cachedSpoken));
  // Queue the real answer behind a talker line that is still being spoken. Late talker lines
  // that have not started are dropped, and an earlier version of the answer is replaced.
  // `turn` is the question it answers, for merging and the timing log.
  const speakAnswer = (id, text, turn) =>
    speech.enqueue(
      { ...answerItem(id, text), onStart: turn ? () => audible(turn, "answer") : undefined },
      { replace: true, drop: "talker" },
    );

  // A clip of question `turn` became audible. The first answer clip ends merging for that question,
  // and the timing log says how long the person waited.
  function audible(turn, kind) {
    if (kind === "answer" && currentTurnRef.current?.turn === turn) currentTurnRef.current.answerAudio = true;
    const t = timingRef.current;
    if (!t || t.turn !== turn) return;
    const now = Date.now();
    const pause = t.speechEndedAt ? `; speech end → sent ${t.sentAt - t.speechEndedAt} ms` : "";
    if (t.firstAudio === null) {
      t.firstAudio = now;
      console.info(`[voice] timing: sent → first audio ${now - t.sentAt} ms (${kind})${pause}`);
    }
    if (kind === "answer" && t.answerAudio === null) {
      t.answerAudio = now;
      const fromSpeech = t.speechEndedAt ? `, speech end → answer audio ${now - t.speechEndedAt} ms` : "";
      console.info(`[voice] timing: sent → answer audio ${now - t.sentAt} ms${fromSpeech}`);
    }
  }

  // The answer being spoken right now, if the clip is one (not a filler line), or null.
  const speakingAnswerId = () => {
    const clip = speech.playing;
    return clip?.kind === "answer" && typeof clip.id === "number" ? clip.id : null;
  };

  // Stop the voice because the person cut in (talking over it, tapping the orb, or asking something
  // else). An answer that is cut off is marked, and the model is told when it sees the history.
  // Returns the id of the answer that was cut off, or null.
  function interruptSpeech() {
    const cut = speakingAnswerId();
    if (cut !== null) patch(cut, { interrupted: true });
    if (speech.playing) yieldedAtRef.current = Date.now();
    speech.stop();
    return cut;
  }

  // Barge-in while Genie works on `current` (VITE_VOICE_BARGE_IN, nothing playing, too late to
  // merge by timing): the backend's model judges whether `text` goes on with that question, asks a
  // new one or cancels it. If it cannot tell in time, it is a new question, as barge-in always was.
  async function judgeRemark(current, text, speechEndedAt) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), scribe.turnTaking()?.relation_timeout_ms || 0);
    const left = abandonedIds(current, { replaces: current.userMsgId, inProgress: current.answering });
    const before = messagesRef.current.filter((m) => !left.includes(m.id));
    let relation = null;
    try {
      relation = (await voiceRelation(current.question, text, chatHistory(before), controller.signal)).relation;
    } catch {
      // slow or failed: a new question
    } finally {
      clearTimeout(timer);
    }
    const sameTurn = turnRef.current === current.turn && busyRef.current;
    const action = actOnRelation(relation, sameTurn);
    console.info(`[voice] remark while working: ${relation || "unknown"} → ${action}`);
    if (action === "merge") {
      ask(mergeQuestions(current.question, text), {
        voice: true,
        speechEndedAt,
        continues: current.requestId,
        replaces: current.userMsgId,
      });
    } else if (action === "cancel") {
      cancelTurn();
    } else {
      ask(text, { voice: true, speechEndedAt });
    }
  }

  // Stop working on the current question without asking another (the person said to stop).
  function cancelTurn() {
    abortChatRef.current?.abort();
    turnRef.current++; // the aborted question no longer owns the status
    currentTurnRef.current = null;
    speech.stop();
    setStatus("");
    setStreaming(false);
  }

  // Ask `question`. Options, for voice turns:
  //   voice: it was spoken (only spoken questions can have more speech merged into them)
  //   speechEndedAt: about when the person stopped talking, for the timing log
  //   continues, replaces: it is a merge; the request id and the user message of the question it
  //     replaces, which are abandoned and removed
  async function ask(question, { voice = false, speechEndedAt = null, continues = null, replaces = null } = {}) {
    const cutId = speakingAnswerId();
    // Before this question is added. The question it replaces (a merge) is not history, and neither
    // is the partial answer of a turn it aborts (removed from the chat once that turn has stopped).
    const current = currentTurnRef.current;
    const left = abandonedIds(current, { replaces, inProgress: !!current?.answering });
    const earlier = messagesRef.current.filter((m) => !left.includes(m.id));
    const history = chatHistory(earlier, cutId);
    setVoiceNotice("");
    interruptSpeech(); // a new question ends whatever was still being said
    yieldedAtRef.current = 0; // this is the question they cut in with; the next one waits its turn
    abortChatRef.current?.abort(); // and replaces one that is still being answered
    if (replaces !== null) setMessages((ms) => ms.filter((m) => m.id !== replaces));
    const controller = new AbortController();
    abortChatRef.current = controller;
    const myTurn = ++turnRef.current;
    const sinceName = sinceNameRef.current;
    const requestId = newRequestId();
    let saidName = false; // Genie spoke the person's name during this turn
    const userMsgId = add({ role: "user", text: question });
    const sentAt = Date.now();
    const thisTurn = {
      turn: myTurn,
      question,
      userMsgId,
      requestId,
      voice,
      committedAt: sentAt,
      answerAudio: false,
      answerMsgId: null, // the assistant message, once the answer starts arriving
      answering: true,
    };
    currentTurnRef.current = thisTurn;
    timingRef.current = { turn: myTurn, sentAt, speechEndedAt, firstAudio: null, answerAudio: null };
    setStatus("Thinking…");
    setStreaming(true);
    let id = null; // the assistant message, created when the first piece of the answer arrives
    let text = "";
    let spokenStarted = null; // what has been queued for speech so far, to see if it is all there is
    const spokenParts = []; // sentences of the answer already queued (sentence streaming)
    // `voice`: the answer was spoken in voice mode, so its history turn says what was said aloud.
    const spokenAloud = voiceOpenRef.current;
    const message = () => {
      if (id === null) {
        id = add({ role: "assistant", text: "", spoken: "", voice: spokenAloud });
        thisTurn.answerMsgId = id;
        setStatus("");
      }
      return id;
    };
    try {
      const res = await chatStream(question, incidentRef.current, history, {
        voice: voiceOpenRef.current,
        signal: controller.signal,
        sinceName,
        localHour: new Date().getHours(),
        requestId,
        continues,
        // The talking agent: a short line to say while the answer is being prepared. It is
        // spoken and shown as a caption, but is not a chat message.
        onSay: (kind, line) => {
          if (!voiceOpenRef.current) return;
          if (kind === "chat") spokenStarted = line; // small talk: this is the whole reply
          if (mentionsName(line, userRef.current?.name)) saidName = true;
          speech.enqueue({ id: "talker", text: line, kind: "talker", onStart: () => audible(myTurn, "talker") });
        },
        // The answer's speech starts here, while the written answer is still arriving.
        onSpoken: (spoken) => {
          const mid = message();
          patch(mid, { spoken });
          if (!shouldSpeak()) return;
          spokenStarted = spoken;
          speakAnswer(mid, spoken, myTurn);
        },
        // Sentence streaming: each finished sentence is spoken as it arrives, one after another and
        // never cutting the one before it off. Only the first sentence drops waiting filler lines.
        onSpokenPart: (sentence) => {
          const mid = message();
          spokenParts.push(sentence);
          const spoken = spokenParts.join(" ");
          patch(mid, { spoken });
          if (!shouldSpeak()) return;
          spokenStarted = spoken;
          // Each part is its own clip, so none of them is kept as the message's replayable audio.
          const clip = {
            ...answerItem(mid, sentence),
            onCached: undefined,
            onStart: () => audible(myTurn, "answer"),
          };
          speech.enqueue(clip, spokenParts.length === 1 ? { drop: "talker" } : {});
        },
        onAnswer: (piece) => {
          text += piece;
          patch(message(), { text });
        },
      });
      setStatus("");
      if (mentionsName(res.spoken, userRef.current?.name)) saidName = true;
      if (res.repeat) {
        // "Say that again": play the last answer from its saved audio, add nothing to the chat.
        const last = [...messagesRef.current].reverse().find((m) => m.role === "assistant" && m.spoken);
        if (last) speak(last.id, last.spoken, last.audioUrl, last.audioSpoken);
        return;
      }
      // Follow-ups stay on this incident until an answer is about something else. Small talk
      // in between does not change which incident is being discussed.
      if (res.kind !== "chat") incidentRef.current = res.incident?.number ?? null;
      const final = {
        text: res.answer,
        spoken: res.spoken,
        sources: res.sources,
        grounded: res.grounded,
        incident: res.incident,
        choices: res.choices,
        suggestions: res.suggestions,
        pendingAction: res.pending_action,
      };
      if (id === null) id = add({ role: "assistant", voice: spokenAloud, ...final });
      else patch(id, final);
      // Answers that were not streamed, or whose spoken text changed, are spoken now.
      if (shouldSpeak() && spokenStarted !== res.spoken) speakAnswer(id, res.spoken, myTurn);
    } catch (e) {
      const superseded = turnRef.current !== myTurn;
      if (!superseded) speech.stop(); // a newer question owns the audio and the status
      if (id !== null) {
        const partial = id;
        setMessages((ms) => ms.filter((m) => m.id !== partial));
      }
      if (!superseded) {
        setStatus("");
        add({ role: "error", text: e.message });
        setVoiceNotice(e.message);
      }
    } finally {
      thisTurn.answering = false;
      if (turnRef.current === myTurn) {
        setStreaming(false);
        sinceNameRef.current = saidName ? 0 : Math.min(sinceName + 1, 99);
      }
      refreshUsage(); // answered, refused (429) or cut short, the count may have changed
    }
  }

  // The Confirm or Cancel button of a change Genie proposed in message `messageId`. Confirming adds
  // Genie's report of what was written as a new answer, spoken like any other.
  async function decideAction(messageId, action, confirm) {
    patch(messageId, { actionOutcome: "working" });
    try {
      if (!confirm) {
        await cancelAction(action.id);
        patch(messageId, { actionOutcome: "cancelled" });
        return;
      }
      const res = await confirmAction(action.id);
      patch(messageId, { actionOutcome: "confirmed" });
      if (res.incident) incidentRef.current = res.incident.number;
      const id = add({
        role: "assistant",
        voice: voiceOpenRef.current,
        text: res.answer,
        spoken: res.spoken,
        sources: res.sources,
        grounded: res.grounded,
        incident: res.incident,
        choices: res.choices,
        suggestions: res.suggestions,
      });
      if (shouldSpeak()) speakAnswer(id, res.spoken);
    } catch (e) {
      // 404: it expired or was already handled (a spoken "yes" got there first). Nothing to retry.
      patch(messageId, { actionOutcome: e.status === 404 ? "closed" : undefined });
      add({ role: "error", text: e.message });
    }
  }
  const actionProps = (m) =>
    m?.pendingAction
      ? {
          // The card counts down to expiry itself, so the status here ignores the time.
          actionStatus: actionStatus(m, messages, 0),
          onConfirmAction: () => decideAction(m.id, m.pendingAction, true),
          onCancelAction: () => decideAction(m.id, m.pendingAction, false),
        }
      : {};

  // Start fresh for whoever is using the app now: no earlier chat, no earlier incident, and the
  // name counts as not used lately.
  async function resetConversation() {
    abortChatRef.current?.abort(); // an answer for the previous person must not arrive here
    turnRef.current++;
    try {
      await closeVoice();
    } catch (e) {
      // Voice mode is shut regardless (closeVoice clears that state first); what follows must still
      // run, or the previous person's chat would stay on screen.
      console.warn("[voice] could not stop the recorder cleanly", e);
    }
    setMessages([]);
    setStatus("");
    setStreaming(false);
    incidentRef.current = null;
    sinceNameRef.current = 99;
    lastVoiceCloseRef.current = 0;
    setView("chat");
  }

  async function onSignedIn(u) {
    await resetConversation();
    setSignOutError("");
    userRef.current = u; // so the counter fetched next is for this person
    setUser(u);
  }

  async function signOut() {
    setSignOutError("");
    const failed = await trySignOut(apiLogout);
    if (failed) {
      // The session cookie survives, so showing the person as signed out would be a lie.
      setSignOutError(failed);
      return;
    }
    await resetConversation();
    setUser(null);
  }

  // Record-and-upload path, used when realtime voice input cannot start. There is no pause
  // detection here, so the person taps the orb when they are done.
  async function startBatchRecording() {
    try {
      await recorder.start();
      // Voice mode was closed or the mic muted while the browser was still asking for permission.
      if (!voiceOpenRef.current || voiceHoldRef.current) await recorder.stop();
    } catch {
      setVoiceNotice("Microphone access was denied or is unavailable.");
      setVoiceHold(true);
    }
  }

  async function sendRecording() {
    setStatus("Transcribing…"); // before stopping, so the mic is never seen as idle in between
    try {
      const blob = await recorder.stop();
      await ask(await stt(blob));
    } catch (e) {
      setStatus("");
      setVoiceNotice(e.message);
    }
  }

  // Open the microphone. With realtime input this happens once per voice conversation; the same
  // session then serves every question.
  async function listen() {
    if (voiceStartingRef.current) return;
    voiceStartingRef.current = true;
    try {
      if (batchModeRef.current) {
        // One recorded turn, then realtime gets another chance on the next idle moment.
        batchModeRef.current = false;
        setBatchMode(false);
        if (voiceOpenRef.current) await startBatchRecording();
        return;
      }
      await scribe.start();
      prefetchScribe(); // the token is single-use, so have the next session's ready
    } catch {
      batchModeRef.current = true;
      setBatchMode(true);
    } finally {
      voiceStartingRef.current = false;
    }
  }

  // Open voice mode. Genie greets first, for the time of day and by name when signed in, unless
  // voice mode was only just closed. The mic stays closed until the greeting has been said.
  async function openVoice() {
    stopAudio();
    setVoiceNotice("");
    setVoiceHold(false);
    setVoiceFrom(nextId);
    voiceOpenRef.current = true;
    setVoiceOpen(true);
    if (Date.now() - lastVoiceCloseRef.current < GREETING_COOLDOWN_MS) return;

    setVoiceGreeting(true);
    const controller = new AbortController();
    greetingAbortRef.current = controller;
    const timer = setTimeout(() => controller.abort(), GREETING_WAIT_MS);
    try {
      const text = await greeting(new Date().getHours(), controller.signal);
      if (!voiceOpenRef.current) return; // closed while it was loading
      if (mentionsName(text, userRef.current?.name)) sinceNameRef.current = 0;
      const kept = greetingAudioRef.current;
      speech.enqueue({
        id: "talker",
        text,
        kind: "talker",
        cachedUrl: kept?.text === text ? kept.url : undefined,
        cachedSpoken: kept?.text === text ? kept.spokenText : undefined,
        onCached: (url, spokenText) => {
          greetingAudioRef.current = { text, url, spokenText };
        },
      });
    } catch {
      // no greeting this time: the conversation simply starts
    } finally {
      clearTimeout(timer);
      setVoiceGreeting(false);
    }
  }

  async function closeVoice() {
    voiceOpenRef.current = false;
    heldRef.current = [];
    endDuck(false);
    batchModeRef.current = false;
    setBatchMode(false);
    lastVoiceCloseRef.current = Date.now();
    greetingAbortRef.current?.abort();
    setVoiceGreeting(false);
    setVoiceOpen(false);
    scribe.cancel();
    stopAudio();
    if (recorder.recording) await recorder.stop();
  }

  // The session ended (a 401). The sign-in card covers voice mode, so voice mode is closed: left
  // open, its microphone would keep streaming to ElevenLabs behind the card.
  function onSessionLost() {
    if (voiceOpenRef.current) {
      closeVoice().catch((e) => console.warn("[voice] could not stop the recorder cleanly", e));
    }
    setUser(null);
  }
  sessionLostRef.current = onSessionLost;

  function toggleVoiceMic() {
    if (voiceHold) {
      setVoiceNotice("");
      voiceHoldRef.current = false;
      setVoiceHold(false);
    } else {
      voiceHoldRef.current = true; // at once, for a recording that is still waiting for the mic
      setVoiceHold(true);
      scribe.cancel();
      if (recorder.recording) recorder.stop();
    }
  }

  // The microphone opens once when voice mode opens (after the greeting is queued) and stays open
  // until voice mode closes, the mic is muted or the connection fails. It does not depend on
  // whether Genie is speaking or working: what a transcript means is decided in `onCommitted`.
  // In record-and-upload mode the mic must not record Genie, so it waits until Genie is quiet.
  const working = !!status || streaming;
  busyRef.current = working;
  const speakingNow = playingId !== null;
  const batchWait = batchMode && (speakingNow || working);

  // Something said while Genie was busy is asked as soon as the answer has finished playing.
  useEffect(() => {
    if (working || speakingNow || !heldRef.current.length) return;
    const [next, ...rest] = heldRef.current;
    heldRef.current = rest;
    if (voiceOpenRef.current) ask(next, { voice: true });
  }, [working, speakingNow]);
  useEffect(() => {
    if (!voiceOpen || voiceHold || voiceGreeting) return;
    if (scribe.listening || recorder.recording || batchWait) return;
    listen();
  }, [voiceOpen, voiceHold, voiceGreeting, scribe.listening, recorder.recording, batchWait]);

  // With VITE_VOICE_INTERRUPT=false Genie must not hear itself, so the mic stays connected but
  // sends silence while a clip is playing.
  useEffect(() => {
    if (!INTERRUPT) scribe.setMicMuted(speakingNow);
  }, [speakingNow, scribe.ready]);

  // What is being said, for telling Genie's own voice from the person's. Each clip (a talker line,
  // the greeting or an answer) is kept with the text that was really synthesized, which differs
  // from the written text ("P1" and "3" are spoken as words), and with when it ended.
  useEffect(() => {
    const item = speech.playing;
    const now = Date.now();
    const ended = spokenRef.current.map((s) =>
      s.item !== item && s.at === null ? { ...s, at: now } : s,
    );
    if (!item) {
      spokenRef.current = ended;
      return;
    }
    const text = speech.spokenText || item.text; // raw text only until the real one is known
    spokenRef.current = [
      { item, text, at: null },
      ...ended.filter((s) => s.item !== item),
    ].slice(0, 6);
  }, [speech.playing, speech.spokenText]);

  // Genie gets quieter as soon as the person seems to be talking over it, and stays quiet until a
  // transcript confirms it (then the voice stops) or the doubt is cleared (then the volume returns).
  function endDuck(restore = true) {
    clearTimeout(duckTimerRef.current);
    duckTimerRef.current = null;
    if (restore) speech.duck(false);
  }
  function onPersonSpeaking() {
    if (!INTERRUPT) return;
    const audibleFor = speech.playingFor();
    if (audibleFor === null || audibleFor < DUCK_AFTER_MS) return;
    speech.duck(true);
    clearTimeout(duckTimerRef.current);
    duckTimerRef.current = setTimeout(endDuck, CONFIRM_MS);
  }
  useVoiceActivity({
    enabled: voiceOpen && !voiceHold && INTERRUPT && scribe.ready,
    strict: speakingNow,
    getTrack: scribe.micTrack,
    onSpeechStart: onPersonSpeaking,
    // Speech ended without a transcript confirming it: a cough or an echo, Genie carries on.
    onSpeechEnd: () => duckTimerRef.current && endDuck(),
  });

  // The person starts talking over Genie: stop the voice. The same microphone session carries on,
  // so what they were saying becomes their next question.
  useEffect(() => {
    if (!scribe.partial) {
      utteranceStartRef.current = null;
      return;
    }
    utteranceStartRef.current ??= Date.now();
    if (!INTERRUPT || !speakingNow || !hasWords(scribe.partial)) return;
    if (isEchoNow(scribe.partial)) return;
    endDuck(false); // confirmed: stopping resets the volume
    interruptSpeech();
  }, [scribe.partial]);

  // What Genie is doing decides the phase, not whether the mic is open (it always is).
  let phase = null;
  if (voiceOpen) {
    if (speakingNow) phase = "speaking";
    else if (working) phase = "thinking";
    else if (voiceHold) phase = "paused";
    else if (recorder.recording) phase = "listening"; // record-and-upload fallback
    else if (!scribe.ready) phase = "connecting";
    else phase = "listening";
  }

  function onOrb() {
    if (phase === "listening") {
      if (scribe.listening) scribe.stop();
      else sendRecording();
    } else if (phase === "speaking") {
      // Skip a filler line but still hear the answer; interrupt the answer itself otherwise.
      // Either way the mic opens as soon as nothing is left to say.
      if (speech.playing?.kind === "talker") speech.skipTalker();
      else interruptSpeech();
    } else if (phase === "paused") {
      toggleVoiceMic();
    }
  }

  // Captions: what the person is saying now, or the last exchange.
  const session = messages.filter((m) => m.id >= voiceFrom); // this voice session only
  const lastUser = [...session].reverse().find((m) => m.role === "user");
  const lastAssistant = [...session].reverse().find((m) => m.role === "assistant");
  const answered = lastAssistant && lastUser && lastAssistant.id > lastUser.id ? lastAssistant : null;
  // The live transcript shows whenever the person's talking would count: while Genie speaks only
  // if interrupting is on, and while it works only if changing the question is. Genie's own voice
  // leaking into the mic is not shown.
  const hearing =
    phase === "speaking"
      ? INTERRUPT && hasWords(scribe.partial) && !isEchoNow(scribe.partial)
      : phase === "thinking"
        ? BARGE_IN || CONTINUATION_WINDOW_MS > 0 || VOICE_QUEUE_SIZE > 0
        : phase === "listening";
  const userLine = (hearing && scribe.partial) || (phase === "listening" ? "" : lastUser?.text || "");
  // While Genie speaks the caption is the clip being played (a filler line, then the answer).
  const genieLine =
    phase === "speaking"
      ? speech.playing?.text || ""
      : phase === "listening" || phase === "connecting"
        ? ""
        : answered?.spoken || "";

  if (!authReady) return <div className="splash">Loading…</div>;

  return (
    <div className={`app${voiceOpen && splitScreen ? " with-voice" : ""}`}>
      <header>
        <h1>Voice AI Genie</h1>
        <div className="header-actions">
          {usageLabel(usage) && (
            <span className={`usage${outOfQuestions ? " usage-out" : ""}`} role="status">
              {usageLabel(usage)}
            </span>
          )}
          {user && (
            // Everything that belongs to the account is in one menu: edit incidents and sign out.
            <UserMenu
              name={user.name}
              canEditIncidents={adminEnabled && view === "chat"}
              onEditIncidents={() => setView("admin")}
              onSignOut={signOut}
            />
          )}
          <label className="mute">
            <input type="checkbox" checked={muted} onChange={(e) => setMuted(e.target.checked)} />
            Mute voice
          </label>
        </div>
      </header>
      {user && signOutError && (
        <div className="signout-error" role="alert">
          {signOutError}
        </div>
      )}

      {view === "admin" ? (
        <IncidentAdmin
          onClose={() => setView("chat")}
          onAsk={(question) => {
            setView("chat");
            ask(question);
          }}
        />
      ) : (
        <>
      <main>
        {messages.length === 0 && (
          <div className="empty">
            <p>Ask a question by typing, or have a spoken conversation. Answers come from the knowledge base, or from live incident data when you ask about an incident.</p>
            {!voiceOpen && (
              <button type="button" className="talk-cta" onClick={openVoice}>
                Start a voice conversation
              </button>
            )}
            <div className="examples">
              {EXAMPLES.map((q) => (
                <button key={q} type="button" disabled={!!status || streaming} onClick={() => ask(q)}>
                  {q}
                </button>
              ))}
            </div>
          </div>
        )}
        {messages.map((m) => (
          <MessageBubble
            key={m.id}
            message={m}
            playing={playingId === m.id}
            onPlay={() => speak(m.id, m.spoken, m.audioUrl, m.audioSpoken)}
            onStop={interruptSpeech}
            onAsk={(q) => ask(q)}
            busy={!!status || streaming}
            {...actionProps(m)}
          />
        ))}
        {status && <div className="status">{status}</div>}
        <div ref={bottomRef} />
      </main>

      <Composer
        busy={!!status || streaming}
        voiceOpen={voiceOpen}
        onSend={ask}
        onOpenVoice={openVoice}
      />
        </>
      )}

      {voiceOpen && (
        <VoiceOverlay
          phase={phase}
          batch={recorder.recording}
          interruptible={INTERRUPT && scribe.ready}
          changeable={BARGE_IN && scribe.ready}
          userLine={userLine}
          genieLine={genieLine}
          split={splitScreen}
          incident={answered?.incident}
          // Beside the chat the list is already on screen, so the panel does not repeat it.
          choices={splitScreen ? undefined : answered?.choices}
          // The same goes for a proposed change: beside the chat its card is already showing.
          action={splitScreen ? undefined : lastAssistant?.pendingAction}
          {...(splitScreen ? {} : actionProps(lastAssistant))}
          notice={voiceNotice}
          captions={captions}
          micOn={!voiceHold}
          onToggleCaptions={() => setCaptions((c) => !c)}
          onToggleMic={toggleVoiceMic}
          onOrb={onOrb}
          onClose={closeVoice}
        />
      )}

      {!user && <AuthScreen onSignedIn={onSignedIn} />}
    </div>
  );
}

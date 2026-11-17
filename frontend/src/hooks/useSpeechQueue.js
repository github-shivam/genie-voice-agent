import { useRef, useState } from "react";
import { ttsStream } from "../api.js";

const DUCKED_VOLUME = 0.2; // Genie's volume while the person may be talking over it
// A clip whose playback position has not moved for this long is given up on. This covers a TTS
// request that never answers, a stream that stops delivering bytes, and audio that never starts.
// Without it, a stuck clip would keep voice mode on "Speaking" forever. The clock starts when the
// clip's turn comes, so it also bounds the wait for the first audio.
export const STALL_MS = 20000;
const STALL_CHECK_MS = 1000;

// Plays Genie's voice one clip at a time.
//
// There are two kinds of clip. "answer" clips are the real reply. "talker" clips are the short
// lines the talking agent says while the answer is being prepared (acknowledgement, progress).
// A clip that is already playing is never cut off by a later one; the later one waits its turn,
// and its audio is requested right away so it is ready the moment the earlier clip ends.
//
// An item is { id, text, kind, cachedUrl?, cachedSpoken?, onCached?(url, spokenText),
// onError?(message), onStart?(at) }. `onStart` is called when the clip becomes audible. `id` is what the UI uses to show which message is speaking. `spokenText` is
// the normalized text that was actually synthesized (what a microphone hears when Genie's voice
// leaks into it), kept next to a cached clip as `cachedSpoken`.
export function useSpeechQueue() {
  const [playing, setPlaying] = useState(null); // the item being played, or null
  const [spokenText, setSpokenText] = useState(null); // what the playing clip really says
  const currentRef = useRef(null);
  const queueRef = useRef([]);
  const duckedRef = useRef(false); // applies to the clip playing now and to the ones that follow

  function discard(entry) {
    entry.cancelled = true;
    clearInterval(entry.watchdog);
    entry.audio?.pause();
    entry.abort?.();
  }

  // Get the audio for an item going. `ready` resolves once the response has started.
  function prepare(item) {
    const entry = { item, cancelled: false, audio: null, abort: null };
    entry.ready = (async () => {
      if (item.cachedUrl) {
        entry.audio = new Audio(item.cachedUrl);
        return { spokenText: item.cachedSpoken || item.text };
      }
      const stream = await ttsStream(item.text);
      entry.audio = stream.audio;
      entry.abort = stream.abort;
      if (entry.cancelled) stream.abort();
      return stream;
    })();
    entry.ready.catch(() => {}); // a failure is reported when the clip's turn comes
    return entry;
  }

  function playNext() {
    if (currentRef.current) return;
    const entry = queueRef.current.shift();
    if (!entry) {
      setPlaying(null);
      setSpokenText(null);
      return;
    }
    currentRef.current = entry;
    setSpokenText(null); // known once the response has started
    // Counts as speaking from now on, so voice mode does not reopen the mic while the audio
    // is still being fetched.
    setPlaying(entry.item);
    run(entry);
  }

  function finish(entry) {
    clearInterval(entry.watchdog);
    if (currentRef.current !== entry) return;
    currentRef.current = null;
    playNext();
  }

  // Give up on a clip: report why, stop it and move on to the next one. Safe to call more than
  // once for the same clip (an audio error often comes together with a rejected play()).
  function fail(entry, message) {
    if (entry.cancelled) return;
    entry.item.onError?.(message || "Could not play Genie's voice.");
    discard(entry);
    finish(entry);
  }

  // Fail the clip if its playback position stops moving for STALL_MS.
  function watch(entry) {
    let position = null;
    let movedAt = Date.now();
    entry.watchdog = setInterval(() => {
      const now = entry.audio ? entry.audio.currentTime : null;
      if (now !== position) {
        position = now;
        movedAt = Date.now();
      } else if (Date.now() - movedAt >= STALL_MS) {
        fail(entry, "Genie's voice stopped. Please try again.");
      }
    }, STALL_CHECK_MS);
  }

  async function run(entry) {
    watch(entry);
    try {
      const stream = await entry.ready;
      if (entry.cancelled) return;
      if (currentRef.current === entry) setSpokenText(stream.spokenText || entry.item.text);
      stream.cached
        ?.then((url) => entry.item.onCached?.(url, stream.spokenText))
        .catch((e) => {
          if (e.name === "AbortError") return;
          fail(entry, e.message);
        });
      entry.audio.onended = () => finish(entry);
      entry.audio.onerror = () => fail(entry, entry.audio.error?.message);
      entry.audio.volume = duckedRef.current ? DUCKED_VOLUME : 1;
      await entry.audio.play();
      entry.startedAt = Date.now();
      if (!entry.cancelled) entry.item.onStart?.(entry.startedAt);
    } catch (e) {
      if (e.name === "AbortError") return;
      fail(entry, e.message);
    }
  }

  // Lower (or restore) the volume of what is playing, without stopping it. A clip that starts while
  // ducked starts quiet, so a lowered voice never jumps back up between two clips.
  function duck(on) {
    duckedRef.current = on;
    const audio = currentRef.current?.audio;
    if (audio) audio.volume = on ? DUCKED_VOLUME : 1;
  }

  // How long the current clip has been audible, in ms; null if nothing is audible yet.
  function playingFor() {
    const startedAt = currentRef.current?.startedAt;
    return startedAt ? Date.now() - startedAt : null;
  }

  // Remove every waiting or playing clip of `kind`.
  function removeKind(kind) {
    queueRef.current = queueRef.current.filter((entry) => {
      if (entry.item.kind !== kind) return true;
      discard(entry);
      return false;
    });
    const current = currentRef.current;
    if (current?.item.kind === kind) {
      currentRef.current = null;
      discard(current);
    }
  }

  // Add a clip after whatever is playing. `replace` first removes clips of the same kind, and
  // `drop` removes waiting (not yet started) clips of another kind, such as a late talker line.
  function enqueue(item, { replace = false, drop = null } = {}) {
    if (drop) {
      queueRef.current = queueRef.current.filter((entry) => {
        if (entry.item.kind !== drop) return true;
        discard(entry);
        return false;
      });
    }
    if (replace) removeKind(item.kind);
    queueRef.current.push(prepare(item));
    playNext();
  }

  // Stop everything and play this clip now (replays, the Play voice button).
  function playNow(item) {
    stop();
    enqueue(item);
  }

  // Silence the talking agent, including the line being spoken. The answer is not affected.
  function skipTalker() {
    removeKind("talker");
    playNext(); // starts the next clip, or clears `playing` when nothing is left
  }

  function stop() {
    const all = [currentRef.current, ...queueRef.current].filter(Boolean);
    currentRef.current = null;
    queueRef.current = [];
    all.forEach(discard);
    duckedRef.current = false;
    setPlaying(null);
    setSpokenText(null);
  }

  return {
    playing,
    spokenText,
    playingId: playing?.id ?? null,
    enqueue,
    playNow,
    skipTalker,
    stop,
    duck,
    playingFor,
  };
}

import { useEffect, useRef } from "react";

// Voice-activity detection in the browser (Silero VAD, via @ricky0123/vad-web). Scribe only
// reports speech once it has a partial transcript, which takes half a second or more. This reacts
// within a few frames, so Genie can lower its volume the moment the person starts talking and
// stop only when a transcript confirms that it was them and not a cough or an echo.
//
// The model, the audio worklet and the onnxruntime WASM files are served from /vad/ (copied there
// by scripts/copy-vad-assets.mjs before `npm run dev` and `npm run build`).
const ASSET_PATH = "/vad/";
const MODEL = "v5"; // 32 ms frames
const IDLE_THRESHOLD = 0.3; // the library default: sensitive, used while Genie is silent
const SPEAKING_THRESHOLD = 0.8; // while Genie speaks its own echo must not look like a person
const SPEAKING_MIN_MS = 250; // continuous speech needed before it counts while Genie speaks
const DIP_TOLERANCE_MS = 100; // a brief dip in probability does not break "continuous"
const END_SILENCE_MS = 300; // quiet for this long after speech means the speech has ended
const TRACK_WAIT_MS = 3000; // how long to wait for Scribe's microphone track before using our own

const loadVad = () => import("@ricky0123/vad-web");

// Start loading the model code ahead of time so the first interruption is not waiting for it.
export function prefetchVoiceActivity() {
  loadVad().catch(() => {});
}

// The microphone for the VAD. Sharing Scribe's own track (cloned, so that stopping ours never
// stops Scribe's) means both hear exactly the same echo-cancelled audio and the browser opens
// the microphone only once. If that track never shows up, capture a stream of our own.
//
// If voice mode closes meanwhile (`cancelled()`), it never asks for the microphone, and a stream it
// already holds is stopped before it rejects, so the browser's microphone indicator goes off.
export async function microphoneStream(getTrack, cancelled) {
  const until = Date.now() + TRACK_WAIT_MS;
  let stream = null;
  while (!stream && Date.now() < until && !cancelled()) {
    const track = getTrack?.();
    if (track && track.readyState === "live") stream = new MediaStream([track.clone()]);
    else await new Promise((resolve) => setTimeout(resolve, 100));
  }
  if (!stream && !cancelled()) {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
  }
  if (cancelled()) {
    stream?.getTracks().forEach((t) => t.stop());
    throw new Error("closed while loading");
  }
  return stream;
}

// Turns per-frame speech probabilities into "started talking" and "stopped talking" events.
// While `strict()` (Genie is speaking) it demands a higher probability for longer.
export function createSpeechDetector({ strict, onSpeechStart, onSpeechEnd }) {
  let runStart = null; // when the current stretch of speech began
  let dipStart = null; // when the probability last fell below the threshold
  let quietStart = null; // when it fell quiet after speech was reported
  let active = false;

  return function frame(probability, now) {
    const strictNow = strict();
    const threshold = strictNow ? SPEAKING_THRESHOLD : IDLE_THRESHOLD;
    const minMs = strictNow ? SPEAKING_MIN_MS : 0;

    if (probability >= threshold) {
      dipStart = null;
      quietStart = null;
      runStart ??= now;
      if (!active && now - runStart >= minMs) {
        active = true;
        onSpeechStart();
      }
      return;
    }
    if (!active) {
      dipStart ??= now;
      if (now - dipStart > DIP_TOLERANCE_MS) runStart = null;
      return;
    }
    quietStart ??= now;
    if (now - quietStart >= END_SILENCE_MS) {
      active = false;
      runStart = null;
      dipStart = null;
      quietStart = null;
      onSpeechEnd();
    }
  };
}

// Runs the VAD while `enabled` (voice mode is open, the mic is on and the realtime session is
// live). `strict` is true while Genie is speaking. `getTrack()` gives Scribe's live microphone
// track. onSpeechStart / onSpeechEnd report the person starting and stopping. If the VAD cannot be
// loaded, onUnavailable is called once and the app simply relies on transcripts to interrupt.
export function useVoiceActivity({ enabled, strict, getTrack, onSpeechStart, onSpeechEnd, onUnavailable }) {
  const latest = useRef({});
  latest.current = { strict, getTrack, onSpeechStart, onSpeechEnd, onUnavailable };

  useEffect(() => {
    if (!enabled) return undefined;
    let cancelled = false;
    let vad = null;
    let context = null;
    let stream = null;

    (async () => {
      try {
        const { MicVAD } = await loadVad();
        // Rejects, holding no live track, if voice mode closed meanwhile; the catch below releases.
        stream = await microphoneStream((...a) => latest.current.getTrack?.(...a), () => cancelled);
        const sampleRate = stream.getAudioTracks()[0]?.getSettings().sampleRate;
        // Firefox cannot connect a stream to an AudioContext running at another sample rate.
        context = new AudioContext(sampleRate ? { sampleRate } : {});
        const detect = createSpeechDetector({
          strict: () => !!latest.current.strict,
          onSpeechStart: () => latest.current.onSpeechStart?.(),
          onSpeechEnd: () => latest.current.onSpeechEnd?.(),
        });
        vad = await MicVAD.new({
          model: MODEL,
          baseAssetPath: ASSET_PATH,
          onnxWASMBasePath: ASSET_PATH,
          audioContext: context,
          getStream: async () => stream,
          pauseStream: async (s) => s.getTracks().forEach((t) => t.stop()),
          resumeStream: async () => stream,
          // Our own thresholds drive the events (see createSpeechDetector); the library's are not used.
          onFrameProcessed: (probabilities) => detect(probabilities.isSpeech, performance.now()),
          onSpeechStart: () => {},
          onSpeechEnd: () => {},
        });
        if (cancelled) throw new Error("closed while loading");
      } catch (e) {
        if (!cancelled) {
          console.warn("[voice] voice-activity detection is unavailable; interrupting relies on transcripts", e);
          latest.current.onUnavailable?.(e);
        }
        await release();
      }
    })();

    async function release() {
      const v = vad;
      vad = null;
      try {
        await v?.destroy();
      } catch {
        // never started
      }
      stream?.getTracks().forEach((t) => t.stop());
      try {
        await context?.close();
      } catch {
        // already closed
      }
    }

    return () => {
      cancelled = true;
      release();
    };
  }, [enabled]);
}

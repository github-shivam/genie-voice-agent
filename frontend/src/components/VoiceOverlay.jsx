import { useEffect, useRef } from "react";
import ActionCard from "./ActionCard.jsx";

const LABELS = {
  connecting: "Getting ready…",
  listening: "Listening",
  thinking: "Thinking",
  speaking: "Speaking",
  paused: "Mic is off",
};

function hintFor(phase, batch, interruptible, changeable) {
  if (phase === "thinking" && changeable) return "Still listening. Talk to change your question.";
  if (phase === "listening") {
    return batch ? "Tap when you're done" : "Just talk. I'll answer when you pause, or tap to send now.";
  }
  if (phase === "speaking") return interruptible ? "Just start talking to interrupt" : "Tap to interrupt";
  if (phase === "paused") return "Tap to start talking again";
  return "";
}

const icon = { width: 24, height: 24, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", strokeWidth: 2, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": true };

function MicIcon({ off }) {
  return (
    <svg {...icon}>
      <rect x="9" y="3" width="6" height="11" rx="3" />
      <path d="M5 11a7 7 0 0 0 14 0M12 18v3" />
      {off && <path d="M4 4l16 16" />}
    </svg>
  );
}

function CloseIcon() {
  return (
    <svg {...icon}>
      <path d="M6 6l12 12M18 6L6 18" />
    </svg>
  );
}

function CaptionsIcon() {
  return (
    <svg {...icon}>
      <rect x="3" y="5" width="18" height="14" rx="3" />
      <path d="M10 10.5a2 2 0 1 0 0 3M17 10.5a2 2 0 1 0 0 3" />
    </svg>
  );
}

// Full-screen voice conversation. It only draws the state it is given; App.jsx runs the loop
// (listen, think, speak, listen again).
export default function VoiceOverlay({
  phase,
  batch,
  interruptible,
  changeable,
  split,
  userLine,
  genieLine,
  incident,
  choices,
  action,
  actionStatus,
  onConfirmAction,
  onCancelAction,
  notice,
  captions,
  micOn,
  onToggleCaptions,
  onToggleMic,
  onOrb,
  onClose,
}) {
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    const opener = document.activeElement;
    const onKey = (e) => {
      if (e.key === "Escape") closeRef.current();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      opener?.focus?.();
    };
  }, []);

  const orbLabel =
    phase === "speaking"
      ? "Interrupt and speak"
      : phase === "paused"
        ? "Turn the microphone back on"
        : phase === "listening"
          ? "Send what you said now"
          : LABELS[phase];

  return (
    // Beside the chat (split) the rest of the page stays usable, so it is not a modal dialog.
    <div
      className={`voice${split ? " split" : ""}`}
      role="dialog"
      aria-modal={!split}
      aria-label="Voice conversation"
      data-phase={phase}
    >
      <div className="voice-bg" aria-hidden="true">
        <span />
        <span />
        <span />
      </div>

      <div className="voice-top">Voice AI Genie</div>

      <div className="voice-stage">
        <button type="button" className="orb" onClick={onOrb} aria-label={orbLabel} disabled={phase === "thinking" || phase === "connecting"}>
          <span className="orb-ring" />
          <span className="orb-ring" />
          <span className="orb-ring" />
          <span className="orb-spin" />
          <span className="orb-core">
            <span className="orb-bars">
              <i />
              <i />
              <i />
              <i />
              <i />
            </span>
          </span>
        </button>
        <div className="voice-status" aria-live="polite">
          {LABELS[phase]}
        </div>
        <div className="voice-hint">{hintFor(phase, batch, interruptible, changeable)}</div>
      </div>

      {captions && (
        <div className="voice-captions">
          {userLine || genieLine || choices?.length ? (
            <>
              {userLine && (
                <p className="cap-user">
                  <span className="cap-label">You</span>
                  {userLine}
                </p>
              )}
              {genieLine && (
                <p className="cap-genie" aria-live="polite">
                  <span className="cap-label">Genie</span>
                  {genieLine}
                </p>
              )}
              {genieLine && incident && (
                <p className="cap-incident">
                  {incident.number} · {incident.state}
                </p>
              )}
              {/* Incidents Genie has just offered. Stays up while listening, which is when the
                  person is choosing; it goes with the next question. */}
              {choices?.length > 0 && (
                <ol className="cap-choices" aria-label="Incidents to choose from">
                  {choices.map((c) => (
                    <li key={c.number}>
                      <span className="cap-choice-num">{c.number}</span>
                      <span className="cap-choice-title">{c.title}</span>
                      {c.group && <span className="cap-choice-group">{c.group}</span>}
                    </li>
                  ))}
                </ol>
              )}
            </>
          ) : (
            <p className="cap-empty">Captions will appear here</p>
          )}
        </div>
      )}

      {/* A change waiting for confirmation is always shown, captions or not: the person must be
          able to see exactly what a "yes" would write. */}
      {action && (
        <div className="voice-action">
          <ActionCard
            action={action}
            status={actionStatus}
            onConfirm={onConfirmAction}
            onCancel={onCancelAction}
            compact
          />
        </div>
      )}

      {notice && (
        <div className="voice-notice" role="alert">
          {notice}
        </div>
      )}

      <div className="voice-controls">
        <button type="button" className="vbtn" aria-pressed={captions} onClick={onToggleCaptions}>
          <span className="vbtn-icon">
            <CaptionsIcon />
          </span>
          {captions ? "Captions on" : "Captions off"}
        </button>
        <button type="button" className={`vbtn ${micOn ? "" : "off"}`} aria-pressed={!micOn} onClick={onToggleMic}>
          <span className="vbtn-icon">
            <MicIcon off={!micOn} />
          </span>
          {micOn ? "Mute mic" : "Unmute"}
        </button>
        <button type="button" className="vbtn end" onClick={onClose} autoFocus>
          <span className="vbtn-icon">
            <CloseIcon />
          </span>
          End
        </button>
      </div>
    </div>
  );
}

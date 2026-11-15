import { useState } from "react";

// The mic opens the voice conversation (VoiceOverlay); this bar is for typed questions.
export default function Composer({ busy, voiceOpen, onSend, onOpenVoice }) {
  const [text, setText] = useState("");

  function submit(e) {
    e.preventDefault();
    const q = text.trim();
    if (!q || busy) return;
    setText("");
    onSend(q);
  }

  return (
    <form className="composer" onSubmit={submit}>
      <button
        type="button"
        className="mic"
        onClick={onOpenVoice}
        disabled={busy || voiceOpen}
        aria-label="Start a voice conversation"
        title="Talk to Genie"
      >
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
          <path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4" />
        </svg>
      </button>
      <input
        value={text}
        onChange={(e) => setText(e.target.value)}
        placeholder="Type your question…"
        disabled={busy}
        maxLength={2000}
      />
      <button type="submit" disabled={busy || !text.trim()}>
        Send
      </button>
    </form>
  );
}

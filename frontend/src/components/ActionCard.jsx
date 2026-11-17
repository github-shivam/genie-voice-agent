import { useEffect, useState } from "react";
import { STATUS_TEXT, secondsLeft } from "../actions.js";

const NOTE_LABEL = { work_notes: "Work note", comments: "Comment (visible to the caller)" };

// A change Genie proposed, exactly as it will be written, with Confirm and Cancel while it is
// waiting. `status` comes from actionStatus(); while it is "pending" the card counts down itself
// and turns to expired at the end.
export default function ActionCard({ action, status, onConfirm, onCancel, compact = false }) {
  const [now, setNow] = useState(Date.now);
  const waiting = status === "pending";
  useEffect(() => {
    if (!waiting) return undefined;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [waiting]);
  const left = secondsLeft(action, now);
  const shown = waiting && left === 0 ? "expired" : status;

  return (
    <div className={`action-card${compact ? " compact" : ""}`} aria-label="Proposed change">
      <div className="action-head">
        <strong>Proposed change</strong>
        <span className="muted">
          {action.number}
          {action.title ? ` · ${action.title}` : ""}
        </span>
      </div>
      {action.changes.length > 0 && (
        <dl className="action-changes">
          {action.changes.map((c) => (
            <div key={c.field} className="action-change">
              <dt>{c.label}</dt>
              <dd>
                <span className="old">{c.old || "empty"}</span>
                <span aria-hidden="true"> → </span>
                <span className="visually-hidden"> to </span>
                <span className="new">{c.new || "empty"}</span>
              </dd>
            </div>
          ))}
        </dl>
      )}
      {action.note && (
        <div className="action-note">
          <div className="muted">Add {NOTE_LABEL[action.note.element] || "note"}</div>
          <p>{action.note.text}</p>
        </div>
      )}
      {shown === "pending" ? (
        <div className="action-buttons">
          <button type="button" className="confirm" onClick={onConfirm}>
            Confirm
          </button>
          <button type="button" onClick={onCancel}>
            Cancel
          </button>
          <span className="muted" aria-live="off">
            {left}s left · or say "yes" or "no"
          </span>
        </div>
      ) : (
        <div className={`action-status ${shown}`} role="status">
          {STATUS_TEXT[shown]}
        </div>
      )}
    </div>
  );
}

import ReactMarkdown from "react-markdown";
import ActionCard from "./ActionCard.jsx";
import SuggestionChips from "./SuggestionChips.jsx";

const STATE_CLASS = {
  Resolved: "ok",
  Closed: "ok",
  Canceled: "ok",
  "On Hold": "warn",
  "In Progress": "active",
  New: "active",
};

function IncidentCard({ incident: i }) {
  return (
    <div className="incident">
      <div className="incident-head">
        <strong>{i.number}</strong>
        <span className={`badge ${STATE_CLASS[i.state] || ""}`}>{i.state}</span>
        <span className="badge">{i.priority}</span>
      </div>
      <div className="incident-title">{i.title}</div>
      <dl>
        <dt>Group</dt>
        <dd>{i.group || "Unassigned"}</dd>
        <dt>Updated</dt>
        <dd>{i.updated_at} UTC</dd>
        {i.teams_involved.length > 0 && (
          <>
            <dt>Teams</dt>
            <dd>{i.teams_involved.join(", ")}</dd>
          </>
        )}
        {i.blocking_teams.length > 0 && (
          <>
            <dt>Waiting on</dt>
            <dd className="blocking">{i.blocking_teams.join(", ")}</dd>
          </>
        )}
      </dl>
    </div>
  );
}

export default function MessageBubble({
  message: m,
  playing,
  onPlay,
  onStop,
  actionStatus,
  onConfirmAction,
  onCancelAction,
  onAsk,
  busy = false,
}) {
  if (m.role === "user") return <div className="bubble user">{m.text}</div>;
  if (m.role === "error") return <div className="bubble error">{m.text}</div>;

  return (
    <div className="bubble assistant">
      {m.incident && <IncidentCard incident={m.incident} />}
      <ReactMarkdown>{m.text}</ReactMarkdown>
      <SuggestionChips suggestions={m.suggestions} onAsk={onAsk} disabled={busy} />
      {m.pendingAction && (
        <ActionCard
          action={m.pendingAction}
          status={actionStatus}
          onConfirm={onConfirmAction}
          onCancel={onCancelAction}
        />
      )}

      <div className="actions">
        <button type="button" onClick={playing ? onStop : onPlay}>
          {playing ? "■ Stop" : "🔊 Play voice"}
        </button>
        {m.interrupted && <span className="interrupted">interrupted</span>}
        {m.audioError && <span className="audio-error">{m.audioError}</span>}
      </div>

      {m.grounded && (
        <details>
          <summary>Spoken version</summary>
          <p>{m.spoken}</p>
        </details>
      )}

      {m.sources?.length > 0 && (
        <div className="sources">
          Sources: {m.sources.map((s) => s.name).join(", ")}
        </div>
      )}
    </div>
  );
}

import { useEffect, useRef, useState } from "react";
import { adminAddNote, adminIncident, adminIncidents, adminUpdate } from "../api.js";

const STATES = [
  ["1", "New"],
  ["2", "In Progress"],
  ["3", "On Hold"],
  ["6", "Resolved"],
  ["7", "Closed"],
  ["8", "Canceled"],
];
const HOLD_REASONS = [
  ["", "Not set"],
  ["1", "Awaiting Caller"],
  ["3", "Awaiting Problem"],
  ["4", "Awaiting Vendor"],
  ["5", "Awaiting Change"],
];
const PRIORITIES = [
  ["1", "P1 - Critical"],
  ["2", "P2 - High"],
  ["3", "P3 - Moderate"],
  ["4", "P4 - Low"],
  ["5", "P5 - Planning"],
];
const FIELDS = [
  "state",
  "hold_reason",
  "priority",
  "short_description",
  "description",
  "assignment_group",
  "assigned_to",
  "close_notes",
];

const toDraft = (incident) => Object.fromEntries(FIELDS.map((f) => [f, incident[f] ?? ""]));

function Select({ value, options, onChange }) {
  return (
    <select value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map(([v, text]) => (
        <option key={v} value={v}>
          {text}
        </option>
      ))}
    </select>
  );
}

export default function IncidentAdmin({ onClose, onAsk }) {
  const [incidents, setIncidents] = useState([]);
  const [selected, setSelected] = useState(null);
  const [detail, setDetail] = useState(null); // { incident, notes } as stored
  const [draft, setDraft] = useState(null); // the form, edited locally until saved
  const [note, setNote] = useState({ value: "", element: "work_notes", by: "" });
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null); // { error, text }
  // The incident selected right now, readable from async callbacks that closed over an older render.
  const selectedRef = useRef(null);

  function select(number) {
    selectedRef.current = number;
    setSelected(number);
  }

  function updateRow(incident) {
    setIncidents((list) => list.map((i) => (i.number === incident.number ? incident : i)));
  }

  function show(d) {
    setDetail(d);
    setDraft(toDraft(d.incident));
    updateRow(d.incident);
  }

  useEffect(() => {
    adminIncidents()
      .then((rows) => {
        setIncidents(rows);
        if (rows.length) select(rows[0].number);
      })
      .catch((e) => setMessage({ error: true, text: e.message }));
  }, []);

  useEffect(() => {
    if (!selected) return undefined;
    let cancelled = false;
    setDetail(null);
    setMessage(null);
    adminIncident(selected)
      .then((d) => !cancelled && show(d))
      .catch((e) => !cancelled && setMessage({ error: true, text: e.message }));
    return () => {
      cancelled = true;
    };
  }, [selected]);

  // Runs a save for the selected incident. If the user selects a different incident before it
  // finishes, the result must not replace that incident's form: only the list row is refreshed,
  // and the message names the incident it was about.
  async function run(action, success) {
    const target = selected;
    const stillSelected = () => selectedRef.current === target;
    setBusy(true);
    setMessage(null);
    try {
      const d = await action();
      if (stillSelected()) {
        show(d);
        setMessage({ error: false, text: success });
      } else {
        updateRow(d.incident);
        setMessage({ error: false, text: `${target}: ${success}` });
      }
      return true;
    } catch (e) {
      setMessage({ error: true, text: stillSelected() ? e.message : `${target}: ${e.message}` });
      return false;
    } finally {
      setBusy(false);
    }
  }

  const changes = detail
    ? Object.fromEntries(FIELDS.filter((f) => draft[f] !== (detail.incident[f] ?? "")).map((f) => [f, draft[f]]))
    : {};
  const dirty = Object.keys(changes).length > 0;
  const set = (field) => (value) => setDraft((d) => ({ ...d, [field]: value }));
  const text = (field) => ({ value: draft[field], onChange: (e) => set(field)(e.target.value) });

  async function addNote(e) {
    e.preventDefault();
    const body = { value: note.value.trim(), element: note.element };
    if (note.by.trim()) body.by = note.by.trim();
    if (await run(() => adminAddNote(selected, body), "Note added to DynamoDB.")) {
      // Clear only the text that was sent, not anything typed since (possibly for another incident).
      setNote((n) => (n.value.trim() === body.value ? { ...n, value: "" } : n));
    }
  }

  return (
    <div className="admin">
      <div className="admin-bar">
        <strong>Incident editor</strong>
        <span className="muted">Saves straight to DynamoDB. Then ask Genie again.</span>
        <button type="button" onClick={onClose}>
          ← Back to chat
        </button>
      </div>

      {message && <div className={message.error ? "admin-msg error" : "admin-msg"}>{message.text}</div>}

      <div className="admin-body">
        <ul className="admin-list">
          {incidents.map((i) => (
            <li key={i.number}>
              <button
                type="button"
                className={i.number === selected ? "selected" : ""}
                onClick={() => select(i.number)}
              >
                <span className="admin-num">{i.number}</span>
                <span className="admin-title">{i.short_description}</span>
                <span className="admin-meta">
                  {i.state_label} · P{i.priority}
                </span>
              </button>
            </li>
          ))}
          {incidents.length === 0 && !message && <li className="muted">No incidents found.</li>}
        </ul>

        {detail && draft && (
          <div className="admin-detail">
            <form
              onSubmit={(e) => {
                e.preventDefault();
                if (dirty) run(() => adminUpdate(selected, changes), "Saved to DynamoDB.");
              }}
            >
              <h2>
                {detail.incident.number}
                <span className="muted"> · updated {detail.incident.updated_at} UTC</span>
              </h2>

              <label>
                Title
                <input {...text("short_description")} maxLength={200} required />
              </label>
              <label>
                Description
                <textarea {...text("description")} rows={3} maxLength={2000} />
              </label>

              <div className="row">
                <label>
                  State
                  <Select value={draft.state} options={STATES} onChange={set("state")} />
                </label>
                {draft.state === "3" && (
                  <label>
                    On hold because
                    <Select value={draft.hold_reason} options={HOLD_REASONS} onChange={set("hold_reason")} />
                  </label>
                )}
                <label>
                  Priority
                  <Select value={draft.priority} options={PRIORITIES} onChange={set("priority")} />
                </label>
              </div>

              <div className="row">
                <label>
                  Assignment group
                  <input {...text("assignment_group")} maxLength={80} />
                </label>
                <label>
                  Assigned to
                  <input {...text("assigned_to")} maxLength={80} />
                </label>
              </div>

              <label>
                Resolution notes
                <textarea {...text("close_notes")} rows={2} maxLength={1000} />
              </label>

              <div className="admin-actions">
                <button type="submit" className="primary" disabled={!dirty || busy}>
                  {busy ? "Saving…" : "Save changes"}
                </button>
                <button type="button" disabled={!dirty || busy} onClick={() => setDraft(toDraft(detail.incident))}>
                  Discard
                </button>
                <button
                  type="button"
                  disabled={dirty || busy}
                  title={dirty ? "Save your changes first" : ""}
                  onClick={() => onAsk(`What's the latest on ${selected}?`)}
                >
                  Ask Genie about this
                </button>
              </div>
            </form>

            <h3>Work notes</h3>
            <form className="note-form" onSubmit={addNote}>
              <textarea
                value={note.value}
                onChange={(e) => setNote((n) => ({ ...n, value: e.target.value }))}
                placeholder="Add a note, e.g. Waiting on the architect to approve the workaround."
                rows={2}
                maxLength={2000}
              />
              <div className="row">
                <Select
                  value={note.element}
                  options={[
                    ["work_notes", "Work note (internal)"],
                    ["comments", "Comment (customer visible)"],
                  ]}
                  onChange={(element) => setNote((n) => ({ ...n, element }))}
                />
                <input
                  value={note.by}
                  onChange={(e) => setNote((n) => ({ ...n, by: e.target.value }))}
                  placeholder="Your name (optional)"
                  maxLength={60}
                />
                <button type="submit" className="primary" disabled={!note.value.trim() || busy}>
                  Add note
                </button>
              </div>
            </form>

            <ul className="notes">
              {detail.notes.map((n) => (
                <li key={n.sys_id}>
                  <div className="muted">
                    {n.sys_created_on} UTC · {n.sys_created_by}
                    {n.element === "comments" && <span className="badge">comment</span>}
                  </div>
                  <div>{n.value}</div>
                </li>
              ))}
              {detail.notes.length === 0 && <li className="muted">No notes yet.</li>}
            </ul>
          </div>
        )}
      </div>
    </div>
  );
}

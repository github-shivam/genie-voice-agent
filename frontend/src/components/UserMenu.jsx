import { useEffect, useRef, useState } from "react";
import { menuStep } from "../menuKeys.js";

const icon = { width: 18, height: 18, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", strokeWidth: 2, strokeLinecap: "round", strokeLinejoin: "round", "aria-hidden": true };

function UserIcon() {
  return (
    <svg {...icon}>
      <circle cx="12" cy="8" r="4" />
      <path d="M4 21a8 8 0 0 1 16 0" />
    </svg>
  );
}

function ChevronIcon() {
  return (
    <svg {...icon} width="14" height="14">
      <path d="M6 9l6 6 6-6" />
    </svg>
  );
}

// The signed-in person: their name with a user icon. Clicking it opens what belongs to the account,
// which is signing out and, where the incident editor is switched on, editing incidents.
export default function UserMenu({ name, canEditIncidents, onEditIncidents, onSignOut }) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef(null);
  const buttonRef = useRef(null);
  const listRef = useRef(null);

  const items = () => [...(listRef.current?.querySelectorAll('[role="menuitem"]') ?? [])];

  function close(returnFocus = false) {
    setOpen(false);
    if (returnFocus) buttonRef.current?.focus();
  }

  // Opening puts focus on the first item, so the menu works from the keyboard alone.
  useEffect(() => {
    if (open) items()[0]?.focus();
  }, [open]);

  // While open: a click anywhere else closes it, and so does Escape (which then does nothing else, such
  // as closing the voice screen).
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e) => {
      if (!rootRef.current?.contains(e.target)) close();
    };
    const onKey = (e) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      close(true);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  function onMenuKeyDown(e) {
    const all = items();
    const next = menuStep(all.indexOf(document.activeElement), e.key, all.length);
    if (next === null) return;
    e.preventDefault();
    all[next].focus();
  }

  const choose = (action) => () => {
    close();
    action();
  };

  return (
    <div className="user-menu" ref={rootRef}>
      <button
        type="button"
        className="user-button"
        ref={buttonRef}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`Account menu for ${name}`}
        onClick={() => setOpen((o) => !o)}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" && !open) {
            e.preventDefault();
            setOpen(true);
          }
        }}
      >
        <span className="user-avatar">
          <UserIcon />
        </span>
        <span className="user-name">{name}</span>
        <ChevronIcon />
      </button>

      {open && (
        <div className="user-list" role="menu" aria-label="Account" ref={listRef} onKeyDown={onMenuKeyDown}>
          {canEditIncidents && (
            <button type="button" role="menuitem" className="user-item" onClick={choose(onEditIncidents)}>
              Edit incidents
            </button>
          )}
          <button type="button" role="menuitem" className="user-item" onClick={choose(onSignOut)}>
            Sign out
          </button>
        </div>
      )}
    </div>
  );
}

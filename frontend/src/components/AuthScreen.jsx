import { useState } from "react";
import { login, signup } from "../api.js";

const USERNAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{2,29}$/;

// Same rules as the backend (users.py), so mistakes are caught before the request.
function check(mode, f) {
  const errors = {};
  if (mode === "signup") {
    const name = f.name.trim().replace(/\s+/g, " ");
    if (!name) errors.name = "Tell Genie what to call you.";
    else if (name.length > 40 || !/^[\p{L}][\p{L} '’.-]*$/u.test(name))
      errors.name = "Use letters only, up to 40 (spaces, apostrophes, hyphens and dots are fine).";
  }
  if (mode === "signup" && !USERNAME_RE.test(f.username.trim()))
    errors.username = "3 to 30 characters: letters, digits, dots, hyphens or underscores.";
  if (mode === "login" && !f.username.trim()) errors.username = "Enter your username.";
  if (mode === "signup" && f.password.length < 8) errors.password = "Use at least 8 characters.";
  if (mode === "login" && !f.password) errors.password = "Enter your password.";
  if (mode === "signup" && f.confirm !== f.password) errors.confirm = "The passwords do not match.";
  return errors;
}

function Field({ id, label, error, children }) {
  return (
    <div className="auth-field">
      <label htmlFor={id}>{label}</label>
      {children}
      {error && (
        <div className="auth-error" id={`${id}-error`} role="alert">
          {error}
        </div>
      )}
    </div>
  );
}

// Log in, sign up, or carry on as a guest. `onClose` is given when the person came here from the
// chat (so there is somewhere to go back to); the first-visit screen has none. `onGuest` is left out
// when the backend requires sign-in, and then there is no guest button.
export default function AuthScreen({ onSignedIn, onGuest, onClose }) {
  const [mode, setMode] = useState("signup"); // "signup" or "login"
  const [fields, setFields] = useState({ name: "", username: "", password: "", confirm: "" });
  const [errors, setErrors] = useState({});
  const [formError, setFormError] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [busy, setBusy] = useState(false);

  const set = (key) => (e) => setFields((f) => ({ ...f, [key]: e.target.value }));
  const input = (id, key, extra) => ({
    id,
    value: fields[key],
    onChange: set(key),
    disabled: busy,
    "aria-invalid": !!errors[key],
    "aria-describedby": errors[key] ? `${id}-error` : undefined,
    ...extra,
  });

  function switchMode(next) {
    setMode(next);
    setErrors({});
    setFormError("");
  }

  async function submit(e) {
    e.preventDefault();
    const found = check(mode, fields);
    setErrors(found);
    setFormError("");
    if (Object.keys(found).length) return;
    setBusy(true);
    let user;
    try {
      user =
        mode === "signup"
          ? await signup({
              name: fields.name.trim(),
              username: fields.username.trim(),
              password: fields.password,
              confirm_password: fields.confirm,
            })
          : await login({ username: fields.username.trim(), password: fields.password });
    } catch (err) {
      setFormError(err.message);
      setBusy(false);
      return;
    }
    // The account is signed in on the server from here on, so a failure below is not a wrong
    // password: say so, and never leave the form stuck on "One moment…".
    try {
      await onSignedIn(user);
    } catch (err) {
      console.error("[auth] signed in, but the app could not switch over", err);
      setFormError("You are signed in, but the page could not switch over. Please reload it.");
    } finally {
      setBusy(false);
    }
  }

  const signingUp = mode === "signup";

  return (
    <div className="auth" role="dialog" aria-modal="true" aria-labelledby="auth-title">
      <div className="voice-bg" aria-hidden="true">
        <span />
        <span />
        <span />
      </div>

      <div className="auth-card">
        {onClose && (
          <button type="button" className="auth-close" onClick={onClose} aria-label="Close">
            ✕
          </button>
        )}
        <h1 id="auth-title">Voice AI Genie</h1>
        <p className="auth-sub">
          {signingUp
            ? "Create an account to get started."
            : "Welcome back. Log in to pick up where you left off."}
        </p>

        <div className="auth-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={signingUp} onClick={() => switchMode("signup")}>
            Sign up
          </button>
          <button type="button" role="tab" aria-selected={!signingUp} onClick={() => switchMode("login")}>
            Log in
          </button>
        </div>

        <form onSubmit={submit} noValidate>
          {signingUp && (
            <Field id="auth-name" label="What should Genie call you?" error={errors.name}>
              <input {...input("auth-name", "name", { autoComplete: "given-name", maxLength: 60, autoFocus: true })} />
            </Field>
          )}
          <Field id="auth-username" label="Username" error={errors.username}>
            <input
              {...input("auth-username", "username", {
                autoComplete: "username",
                maxLength: 30,
                autoCapitalize: "none",
                spellCheck: false,
                autoFocus: !signingUp,
              })}
            />
          </Field>
          <Field id="auth-password" label="Password" error={errors.password}>
            <div className="auth-password">
              <input
                {...input("auth-password", "password", {
                  type: showPassword ? "text" : "password",
                  autoComplete: signingUp ? "new-password" : "current-password",
                  maxLength: 128,
                })}
              />
              <button
                type="button"
                onClick={() => setShowPassword((s) => !s)}
                aria-pressed={showPassword}
                aria-label="Show password"
              >
                {showPassword ? "Hide" : "Show"}
              </button>
            </div>
          </Field>
          {signingUp && (
            <Field id="auth-confirm" label="Confirm password" error={errors.confirm}>
              <input
                {...input("auth-confirm", "confirm", {
                  type: showPassword ? "text" : "password",
                  autoComplete: "new-password",
                  maxLength: 128,
                })}
              />
            </Field>
          )}

          {formError && (
            <div className="auth-banner" role="alert">
              {formError}
            </div>
          )}

          <button type="submit" className="auth-submit" disabled={busy}>
            {busy ? "One moment…" : signingUp ? "Create account" : "Log in"}
          </button>
        </form>

        {onGuest && (
          <button type="button" className="auth-guest" onClick={onGuest} disabled={busy}>
            Continue as guest
          </button>
        )}
        <p className="auth-note">
          {signingUp
            ? "There is no email, so a forgotten password can't be reset. Pick one you'll remember."
            : onGuest
              ? "Guests can use everything; Genie just won't know their name."
              : "Log in to use Genie."}
        </p>
      </div>
    </div>
  );
}

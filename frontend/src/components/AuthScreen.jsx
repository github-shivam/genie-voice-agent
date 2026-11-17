import { useState } from "react";
import { login } from "../api.js";

function check(f) {
  const errors = {};
  if (!f.username.trim()) errors.username = "Enter your username.";
  if (!f.password) errors.password = "Enter your password.";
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

// The sign-in card, shown whenever nobody is signed in. There is no sign-up and no guest use: the
// username and password are given out by the owner.
export default function AuthScreen({ onSignedIn }) {
  const [fields, setFields] = useState({ username: "", password: "" });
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

  async function submit(e) {
    e.preventDefault();
    const found = check(fields);
    setErrors(found);
    setFormError("");
    if (Object.keys(found).length) return;
    setBusy(true);
    let user;
    try {
      user = await login({ username: fields.username.trim(), password: fields.password });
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

  return (
    <div className="auth" role="dialog" aria-modal="true" aria-labelledby="auth-title">
      <div className="voice-bg" aria-hidden="true">
        <span />
        <span />
        <span />
      </div>

      <div className="auth-card">
        <h1 id="auth-title">Voice AI Genie</h1>
        <p className="auth-sub">Log in to use Genie.</p>

        <form onSubmit={submit} noValidate>
          <Field id="auth-username" label="Username" error={errors.username}>
            <input
              {...input("auth-username", "username", {
                autoComplete: "username",
                maxLength: 30,
                autoCapitalize: "none",
                spellCheck: false,
                autoFocus: true,
              })}
            />
          </Field>
          <Field id="auth-password" label="Password" error={errors.password}>
            <div className="auth-password">
              <input
                {...input("auth-password", "password", {
                  type: showPassword ? "text" : "password",
                  autoComplete: "current-password",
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

          {formError && (
            <div className="auth-banner" role="alert">
              {formError}
            </div>
          )}

          <button type="submit" className="auth-submit" disabled={busy}>
            {busy ? "One moment…" : "Log in"}
          </button>
        </form>

        <p className="auth-note">Use the username and password you were given.</p>
      </div>
    </div>
  );
}

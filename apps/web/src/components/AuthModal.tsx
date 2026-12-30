"use client";

import { useEffect, useState, type FormEvent } from "react";
import { useAuth } from "@/auth/AuthContext";
import { useModalLifecycle } from "@/hooks/useModalLifecycle";

function CloseIcon() {
  return (
    <svg viewBox="0 0 14 14" fill="none" aria-hidden="true">
      <path
        d="M2 2l10 10M12 2L2 12"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
      />
    </svg>
  );
}

export default function AuthModal() {
  const { modal } = useAuth();
  if (!modal) return null;
  return <AuthModalBody mode={modal} />;
}

function AuthModalBody({ mode }: { mode: "login" | "signup" }) {
  const { closeAuth, openAuth, login, signup, authNotice } = useAuth();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [reveal, setReveal] = useState(false);
  const { closing, close, dialogRef, overlayProps } = useModalLifecycle(closeAuth);

  const isSignup = mode === "signup";

  // the same component instance survives a tab switch — stale error/busy
  // state must not leak across modes
  useEffect(() => {
    setError("");
    setBusy(false);
  }, [mode]);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setError("");
    setBusy(true);
    const form = new FormData(e.currentTarget);
    try {
      if (isSignup) {
        await signup({
          email: form.get("email"),
          password: form.get("password"),
          displayName: form.get("displayName"),
        });
      } else {
        await login({ email: form.get("email"), password: form.get("password") });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Something went wrong. Try again.");
      setBusy(false);
    }
  }

  return (
    <div className={`modal-overlay ${closing ? "closing" : ""}`} {...overlayProps}>
      <div
        className="modal card"
        role="dialog"
        aria-modal="true"
        aria-label={isSignup ? "Create an account" : "Sign in"}
        ref={dialogRef}
      >
        <button className="modal-x" onClick={close} aria-label="Close">
          <CloseIcon />
        </button>

        <div
          className={`segmented auth-tabs sentence ${isSignup ? "alt" : ""}`}
          role="group"
          aria-label="Authentication mode"
        >
          <span className="seg-thumb" aria-hidden="true" />
          <button
            className={!isSignup ? "active" : ""}
            aria-pressed={!isSignup}
            onClick={() => openAuth("login")}>
            Sign in
          </button>
          <button
            className={isSignup ? "active" : ""}
            aria-pressed={isSignup}
            onClick={() => openAuth("signup")}>
            Create account
          </button>
        </div>

        <h2 className="modal-title">
          {isSignup ? "Join Meridian" : "Welcome back"}
        </h2>
        <p className="modal-sub">
          {isSignup
            ? "Create an account — every trader starts with $1,000 in virtual funds."
            : "Sign in to trade, create markets, and track your positions."}
        </p>

        {authNotice && <p className="form-notice">{authNotice}</p>}

        <form onSubmit={submit} className="form">
          {isSignup && (
            <label className="field">
              <span>Display name</span>
              <input
                name="displayName"
                placeholder="Optional · leave blank for a random name"
                maxLength={40}
                autoComplete="nickname"
                autoFocus
              />
            </label>
          )}
          <label className="field">
            <span>Email</span>
            <input
              name="email"
              type="email"
              placeholder="you@example.com"
              autoComplete="email"
              maxLength={254}
              required
              autoFocus={!isSignup}
            />
          </label>
          <div className="field">
            <label htmlFor="auth-password">Password</label>
            <input
              id="auth-password"
              name="password"
              type={reveal ? "text" : "password"}
              placeholder={isSignup ? "At least 6 characters" : undefined}
              autoComplete={isSignup ? "new-password" : "current-password"}
              required
              minLength={isSignup ? 6 : undefined}
              maxLength={128}
            />
            <button
              type="button"
              className="field-toggle"
              onClick={() => setReveal((v) => !v)}
            >
              {reveal ? "Hide password" : "Show password"}
            </button>
          </div>

          {error && <div className="form-error" role="alert">{error}</div>}

          <button className="btn btn-primary btn-block" disabled={busy}>
            {busy
              ? isSignup
                ? "Creating account…"
                : "Signing in…"
              : isSignup
                ? "Create account"
                : "Sign in"}
          </button>
        </form>
      </div>
    </div>
  );
}

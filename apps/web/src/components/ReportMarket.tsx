"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { createPortal } from "react-dom";
import { api } from "@/lib/api";
import { useAuth } from "@/auth/AuthContext";
import { useToast } from "@/components/Toast";
import { useModalLifecycle } from "@/hooks/useModalLifecycle";

const REASONS = [
  ["offensive", "Offensive or harmful"],
  ["personal", "About a private person"],
  ["unclear", "Can't be settled fairly"],
  ["spam", "Spam or a duplicate"],
  ["other", "Something else"],
] as const;

export default function ReportMarket({ slug }: { slug: string }) {
  const { user, modal, openAuth } = useAuth();
  const [open, setOpen] = useState(false);

  /* signed out, reporting goes through sign-in first and then carries on to
     the form; closing sign-in drops the intent (as "New market" does) */
  const wanted = useRef(false);
  const start = () => {
    if (user) return setOpen(true);
    wanted.current = true;
    openAuth("login", "Sign in to report this market.");
  };
  useEffect(() => {
    if (!wanted.current || modal) return;
    wanted.current = false;
    if (user) setOpen(true);
  }, [user, modal]);

  return (
    <>
      <button className="footer-toggle" onClick={start}>
        Report this market
      </button>
      {open && <ReportDialog slug={slug} onClose={() => setOpen(false)} />}
    </>
  );
}

function ReportDialog({ slug, onClose }: { slug: string; onClose: () => void }) {
  const showToast = useToast();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const { closing, close, dialogRef, overlayProps } = useModalLifecycle(onClose);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    setError("");
    setBusy(true);
    try {
      await api.reportMarket(slug, {
        reason: form.get("reason"),
        details: form.get("details"),
      });
      showToast("Report sent. Thank you.");
      close();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Something went wrong. Try again.");
      setBusy(false);
    }
  }

  // the side panel it is opened from is its own layer, below the page's text
  return createPortal(
    <div className={`modal-overlay ${closing ? "closing" : ""}`} {...overlayProps}>
      <div
        className="modal card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="report-title"
        ref={dialogRef}
      >
        <h2 className="modal-title" id="report-title">
          Report this market
        </h2>
        <p className="modal-sub">Only the site owner sees your report.</p>
        <form onSubmit={submit} className="form">
          <label className="field">
            <span>What&apos;s wrong</span>
            <select name="reason" required defaultValue="" autoFocus>
              <option value="" disabled>
                Choose a reason
              </option>
              {REASONS.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Details (optional)</span>
            <textarea name="details" rows={3} maxLength={500} />
          </label>
          {error && (
            <div className="form-error" role="alert">
              {error}
            </div>
          )}
          <button className="btn btn-primary btn-block" disabled={busy}>
            {busy ? "Sending…" : "Send report"}
          </button>
          <button type="button" className="btn-ghost btn-block" onClick={close}>
            Cancel
          </button>
        </form>
      </div>
    </div>,
    document.body,
  );
}

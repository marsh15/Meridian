"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { useAuth } from "@/auth/AuthContext";
import { useToast } from "@/components/Toast";
import { fmtMoney } from "@/lib/format";
import { AnimatedNumber } from "@/components/AnimatedPrice";
import { isMacPlatform } from "@/hooks/useHotkeys";

function SearchIcon() {
  return (
    <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <circle cx="6.5" cy="6.5" r="4.5" stroke="currentColor" strokeWidth="1.6" />
      <path d="M10 10l4 4" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
    </svg>
  );
}

function ResetIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <path
        d="M3 12a9 9 0 1 0 2.64-6.36L3 8"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path d="M3 3v5h5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function SignOutIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <path
        d="M9 4H5v16h4M15 8l4 4-4 4M19 12H9"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

const NAV = [
  ["/", "Markets"],
  ["/leaderboard", "Leaderboard"],
  ["/categories", "Categories"],
  ["/portfolio", "Portfolio"],
] as const;

export default function Header() {
  const { user, ready, logout, resetAccount, openAuth } = useAuth();
  const pathname = usePathname();
  const showToast = useToast();
  const resetDialog = useRef<HTMLDialogElement>(null);
  const [resetting, setResetting] = useState(false);
  const [resetError, setResetError] = useState("");
  /* the ⌘/Ctrl hint differs per platform — decide after mount so server and
     first client render agree */
  const [mounted, setMounted] = useState(false);
  useEffect(() => setMounted(true), []);

  async function confirmReset() {
    if (resetting) return;
    setResetting(true);
    setResetError("");
    try {
      await resetAccount();
      resetDialog.current?.close();
      showToast("Account reset. Your balance is back to $1,000.");
    } catch (err) {
      setResetError(err instanceof Error ? err.message : "Unable to reset your account.");
    } finally {
      setResetting(false);
    }
  }

  return (
    <header className={`site-header ${ready && user ? "signed-in" : ""}`}>
      <div className="wrap header-inner">
        <Link href="/" className="logo" aria-label="Meridian home">
          <span className="logo-mark" aria-hidden="true">
            <svg viewBox="0 0 14 14" fill="none">
              <path d="M1 7L7 1l6 6-6 6z" fill="currentColor" />
            </svg>
          </span>
          <span className="logo-word">Meridian</span>
        </Link>

        <nav className="header-nav" aria-label="Main">
          {NAV.map(([href, label]) => (
            <Link key={href} href={href} aria-current={pathname === href ? "page" : undefined}>
              {label}
            </Link>
          ))}
        </nav>

        <div className="header-spacer" />

        <button
          className="btn-ghost search-trigger"
          aria-label="Search (Command K)"
          onClick={() => window.dispatchEvent(new Event("meridian:open-palette"))}
        >
          <SearchIcon />
          <span className="search-trigger-label">Search</span>
          <kbd className="palette-kbd" aria-hidden="true">
            {mounted && !isMacPlatform() ? "Ctrl K" : "⌘K"}
          </kbd>
        </button>

        {ready && user && (
          <Link
            className="user-chip"
            href={`/u/id/${user.id}`}
            title={`Signed in as ${user.email}`}
            aria-label={`${user.displayName}, your public profile`}
          >
            <span className="user-avatar" aria-hidden="true">
              {user.displayName.slice(0, 1).toUpperCase()}
            </span>
            <span className="user-name">{user.displayName}</span>
          </Link>
        )}
        {ready && user && (
          <div className="balance-pill" title="Virtual balance">
            <span className="balance-dot" aria-hidden="true" />
            <span className="amount">
              <AnimatedNumber value={user.balanceCents} format={(v) => fmtMoney(Math.round(v))} />
            </span>
          </div>
        )}
        {ready && user ? (
          <div className="header-actions">
            <button
              className="btn-ghost"
              aria-label="Reset account"
              aria-haspopup="dialog"
              onClick={() => {
                setResetError("");
                resetDialog.current?.showModal();
              }}
            >
              <ResetIcon />
              <span className="action-label">Reset</span>
            </button>
            <dialog
              ref={resetDialog}
              className="modal card reset-dialog"
              aria-labelledby="reset-title"
              aria-describedby="reset-details"
              onCancel={(event) => { if (resetting) event.preventDefault(); }}
            >
              <h2 id="reset-title" className="modal-title">Reset account?</h2>
              <p id="reset-details" className="modal-sub">
                This sells all open positions, rounds each sale down to whole cents and
                restores your balance to $1,000. Your trading history stays. If you hold
                shares in a closed market, you must wait for settlement first.
              </p>
              {resetError && <p role="alert" className="form-error">{resetError}</p>}
              <div className="reset-actions">
                <button className="btn-ghost" disabled={resetting}
                  onClick={() => resetDialog.current?.close()}>Cancel</button>
                <button className="btn btn-primary" disabled={resetting} onClick={confirmReset}>
                  {resetting ? "Resetting…" : "Confirm reset"}
                </button>
              </div>
            </dialog>
            <button
              className="btn-ghost"
              onClick={() =>
                logout().catch(() =>
                  showToast("Couldn't sign you out. Check your connection and try again.", true),
                )
              }
            >
              <SignOutIcon />
              <span className="action-label">Sign out</span>
            </button>
          </div>
        ) : ready ? (
          <button className="btn btn-primary btn-header" onClick={() => openAuth("login")}>
            Sign in
          </button>
        ) : null}
      </div>
    </header>
  );
}

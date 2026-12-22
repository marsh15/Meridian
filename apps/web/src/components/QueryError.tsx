"use client";

import { ApiError, isNetworkError } from "@/lib/api";

/* Shown when a query has exhausted its retries. Without it a failed fetch
   looked identical to "no data" — a cold-starting server rendered as an
   empty exchange. */
export default function QueryError({
  what,
  onRetry,
  error,
  compact = false,
}: {
  what: string;
  onRetry: () => void;
  error?: unknown;
  /** inside a card, where the page-sized box would be too much */
  compact?: boolean;
}) {
  const why =
    error instanceof ApiError && error.status >= 400 && error.status < 500
      ? error.message
      : isNetworkError(error)
        ? "Check your connection, then try again."
        : "The server may still be waking up. This usually clears in under a minute.";
  return (
    <div className={compact ? "load-error" : "empty-state"} role="alert">
      <b>Couldn&apos;t load {what}.</b> {why}
      <div className="empty-actions">
        <button className="btn-ghost" onClick={onRetry}>
          Try again
        </button>
      </div>
    </div>
  );
}

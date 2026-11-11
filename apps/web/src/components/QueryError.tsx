"use client";

/* Shown when a query has exhausted its retries. Without it a failed fetch
   looked identical to "no data" — a cold-starting server rendered as an
   empty exchange. */
export default function QueryError({
  what,
  onRetry,
}: {
  what: string;
  onRetry: () => void;
}) {
  return (
    <div className="empty-state" role="alert">
      <b>Couldn&apos;t load {what}.</b> The server may still be waking up
      (free-tier hosts sleep when idle) — this usually clears in under a
      minute.
      <div className="empty-actions">
        <button className="btn btn-primary" onClick={onRetry}>
          Try again
        </button>
      </div>
    </div>
  );
}

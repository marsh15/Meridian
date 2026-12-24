"use client";

/* Pieces shared by the AI brief and "Explain this range". */

import { useEffect, useState } from "react";
import { fmtDate } from "@/lib/format";
import { canRetry, intelErrorMessage, splitCitations } from "@/lib/intel";
import { safeHttpUrl } from "@/lib/safeUrl";

interface SourceRow {
  idx: number;
  title: string;
  url: string;
  publisher: string;
  publishedAt?: string | null;
  quality?: "high" | "medium" | "low" | null;
}

/* citation number → anchors to the numbered row in the source list */
export function Cite({ n, prefix }: { n: number; prefix: string }) {
  return (
    <a className="cite" href={`#${prefix}-${n}`} aria-label={`Source ${n}`}>
      {n}
    </a>
  );
}

export function CitedText({
  text,
  sources,
  prefix,
}: {
  text: string;
  sources: SourceRow[];
  prefix: string;
}) {
  const parts = splitCitations(text, new Set(sources.map((s) => s.idx)));
  return (
    <>
      {parts.map((p, i) =>
        typeof p === "number" ? <Cite key={i} n={p} prefix={prefix} /> : <span key={i}>{p}</span>,
      )}
    </>
  );
}

export function SourceList({ sources, prefix }: { sources: SourceRow[]; prefix: string }) {
  return (
    <ol className="src-list">
      {sources.map((s) => {
        const href = safeHttpUrl(s.url);
        return (
          <li key={s.idx} id={`${prefix}-${s.idx}`} className="src-row">
            <span className="src-idx">[{s.idx}]</span>
            {href ? (
              <a className="src-title" href={href} target="_blank" rel="noreferrer">
                {s.title}
              </a>
            ) : (
              <span className="src-title">{s.title}</span>
            )}
            <span className="src-meta">
              {s.publisher} · {s.publishedAt ? fmtDate(s.publishedAt) : "undated"}
            </span>
            {s.quality && (
              <span className={`qbadge q-${s.quality}`} title="Source quality as judged by the AI">
                {s.quality}
              </span>
            )}
          </li>
        );
      })}
    </ol>
  );
}

export function AiNotice({ model, generatedAt }: { model?: string; generatedAt?: string }) {
  return (
    <p className="ai-notice">
      <b>AI-generated.</b> It can be wrong or out of date, and it isn&apos;t advice. Check the
      sources.
      {(model || generatedAt) && (
        <span className="ai-notice-meta">
          {generatedAt && <> Written {new Date(generatedAt).toLocaleString("en-US")}</>}
          {model && <> by {model}</>}
        </span>
      )}
    </p>
  );
}

/* seconds since `active` turned on: a wait this long needs visible progress */
function useElapsed(active: boolean): number {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    if (!active) return;
    setSeconds(0);
    const started = Date.now();
    const t = setInterval(() => setSeconds(Math.floor((Date.now() - started) / 1000)), 1000);
    return () => clearInterval(t);
  }, [active]);
  return active ? seconds : 0;
}

export function IntelPending({ active, what }: { active: boolean; what: string }) {
  const seconds = useElapsed(active);
  if (!active) return null;
  return (
    <p className="intel-pending">
      {/* the counter would be read out every second; announce the start only */}
      <span role="status">
        {what} This can take a couple of minutes. You can keep trading meanwhile.
      </span>{" "}
      <span className="intel-elapsed" aria-hidden="true">
        {seconds}s
      </span>
    </p>
  );
}

export function IntelError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  return (
    <div className="intel-error" role="alert">
      <span>{intelErrorMessage(error)}</span>
      {canRetry(error) && (
        <button className="btn-mini" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  );
}

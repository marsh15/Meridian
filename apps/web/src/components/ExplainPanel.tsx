"use client";

import { useEffect, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { Driver, Explanation } from "@meridian/contracts";
import { fmtMoney } from "@/lib/format";
import { useAuth } from "@/auth/AuthContext";
import {
  AiNotice,
  Cite,
  CitedText,
  IntelError,
  IntelPending,
  SourceList,
} from "@/components/IntelBits";

const SRC = "explain-src";

/* same ids/labels as the ChartCard range chips */
const RANGE_LABELS: Record<string, string> = {
  "1h": "1H",
  "6h": "6H",
  "1d": "1D",
  "1w": "1W",
  "1m": "1M",
  all: "ALL",
};

const DRIVER_LABELS: Record<Driver["kind"], string> = {
  trade_flow: "Trade flow",
  news: "News",
  lifecycle: "Lifecycle",
  liquidity: "Liquidity",
  other: "Other",
};

function fmtWindowTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime())
    ? iso
    : d.toLocaleString("en-US", {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
      });
}

export default function ExplainPanel({
  slug,
  range,
}: {
  slug: string;
  range: string;
}) {
  const { user, openAuth } = useAuth();
  const [explanation, setExplanation] = useState<Explanation | null>(null);
  const rangeRef = useRef(range);
  const label = RANGE_LABELS[range] ?? range.toUpperCase();

  const { mutate, reset, isPending, isError, error } = useMutation({
    mutationFn: (r: string) => api.explainMove(slug, r),
    onSuccess: (data, r) => {
      // a slow response for an abandoned range must not paint a stale
      // narrative under the new window
      if (r === rangeRef.current && data.explanation.range === r)
        setExplanation(data.explanation);
    },
  });

  /* the narrative is range-specific — switching the window collapses the
     panel back to the idle trigger (in-flight state from the old range
     goes with it) */
  useEffect(() => {
    rangeRef.current = range;
    setExplanation(null);
    reset();
  }, [range, reset]);

  return (
    <div className="explain">
      <div className="explain-head">
        <button
          className="explain-trigger"
          onClick={() => (user ? mutate(range) : openAuth("login"))}
          disabled={isPending}
        >
          <span className="explain-spark" aria-hidden="true">
            ✦
          </span>
          {isPending ? `Analyzing the ${label} range…` : `Explain the ${label} range with AI`}
        </button>
        {explanation && (
          <span className={`conf conf-${explanation.confidence}`}>
            {explanation.confidence} confidence
          </span>
        )}
      </div>

      <IntelPending active={isPending} what={`Reading the ${label} range.`} />
      {isError && <IntelError error={error} onRetry={() => mutate(range)} />}

      {explanation && (
        <div className="explain-body">
          {explanation.facts && (
            <p className="explain-facts">
              <b>Exchange data:</b> {explanation.facts.startPrice ?? "–"}¢ →{" "}
              {explanation.facts.endPrice ?? "–"}¢ · {explanation.facts.trades}{" "}
              {explanation.facts.trades === 1 ? "trade" : "trades"} ·{" "}
              {fmtMoney(explanation.facts.yesBoughtCents)} toward Yes,{" "}
              {fmtMoney(explanation.facts.yesSoldCents)} toward No
            </p>
          )}
          <p className="explain-narrative">
            <CitedText
              text={explanation.narrative}
              sources={explanation.sources}
              prefix={SRC}
            />
          </p>

          {explanation.drivers.length > 0 && (
            <ul className="driver-list">
              {explanation.drivers.map((d, i) => (
                <li key={i} className="driver-row">
                  <span className="driver-chip">
                    <span className="driver-kind">{DRIVER_LABELS[d.kind]}</span>
                    <span className="driver-weight">{Math.round(d.weight * 100)}%</span>
                  </span>
                  <span className="driver-evidence">
                    {d.evidence}
                    {d.citation != null && <Cite n={d.citation} prefix={SRC} />}
                  </span>
                </li>
              ))}
            </ul>
          )}

          <div className="explain-window">
            Window {fmtWindowTime(explanation.window.from)} →{" "}
            {fmtWindowTime(explanation.window.to)}
          </div>

          {explanation.sources.length > 0 ? (
            <SourceList sources={explanation.sources} prefix={SRC} />
          ) : (
            <p className="explain-window">
              No news from this window was found; this rests on the market&apos;s own trades.
            </p>
          )}

          <AiNotice model={explanation.model} generatedAt={explanation.generatedAt} />
        </div>
      )}
    </div>
  );
}

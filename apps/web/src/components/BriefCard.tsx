"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useAuth } from "@/auth/AuthContext";
import {
  AiNotice,
  Cite,
  CitedText,
  IntelError,
  IntelPending,
  SourceList,
} from "@/components/IntelBits";
import type { CasePoint } from "@meridian/contracts";

const SRC = "intel-src";

function CaseList({
  points,
  label,
  variant,
}: {
  points: CasePoint[];
  label: string;
  variant: "bull" | "bear";
}) {
  if (points.length === 0) return null;
  return (
    <div className={`case-col ${variant}`}>
      <div className="case-col-label">{label}</div>
      <ul className="case-list">
        {points.map((p, i) => (
          <li key={i} className="case-point">
            {p.claim}
            {p.citation != null && <Cite n={p.citation} prefix={SRC} />}
          </li>
        ))}
      </ul>
    </div>
  );
}

export default function BriefCard({ slug, settled }: { slug: string; settled: boolean }) {
  const { user } = useAuth();
  const qc = useQueryClient();

  // own query key (not under ["market", slug]): tick-driven invalidations
  // must not re-run the LLM-cached brief fetch. Settlement does: the API
  // retires a brief about odds that no longer exist
  const { data: brief, isLoading, isError, error, refetch, isFetching } = useQuery({
    queryKey: ["brief", slug, settled],
    queryFn: () => api.marketBrief(slug),
  });

  const generate = useMutation({
    mutationFn: () => api.generateBrief(slug),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["brief", slug] });
    },
  });

  if (isLoading) {
    return (
      <section className="card brief-card" aria-busy="true">
        <div className="intel-label">AI brief</div>
        <div className="brief-skels">
          <div className="skel" aria-hidden="true" />
          <div className="skel" aria-hidden="true" />
          <div className="skel" aria-hidden="true" />
        </div>
      </section>
    );
  }

  if (isError) {
    return (
      <section className="card brief-card">
        <div className="intel-label">AI brief</div>
        <IntelError error={error} onRetry={() => void refetch()} />
      </section>
    );
  }

  if (!brief) {
    if (settled) return null; // nothing left to forecast
    return (
      <section className="card brief-card">
        <div className="brief-empty">
          <div>
            <div className="intel-label">AI brief</div>
            <p className="brief-empty-copy">
              A research note written by an AI for this market: the case for
              and against, upcoming catalysts, and the sources it used.
            </p>
          </div>
          <div className="brief-empty-actions">
            <button
              className="btn-mini"
              onClick={() => generate.mutate()}
              disabled={!user || generate.isPending}
            >
              {generate.isPending ? "Generating…" : "Generate brief"}
            </button>
            {!user && <span className="brief-hint">Sign in first</span>}
          </div>
        </div>
        <IntelPending active={generate.isPending} what="Finding sources and writing the brief." />
        {generate.isError && (
          <IntelError error={generate.error} onRetry={() => generate.mutate()} />
        )}
      </section>
    );
  }

  return (
    <section className="card brief-card">
      <div className="brief-top">
        <div className="intel-label">AI brief</div>
        <span className="intel-glyph" aria-hidden="true">
          ✦
        </span>
      </div>
      <h3 className="brief-headline">{brief.headline}</h3>
      <p className="brief-summary">
        <CitedText text={brief.summary} sources={brief.sources} prefix={SRC} />
      </p>

      {(brief.bullish.length > 0 || brief.bearish.length > 0) && (
        <div className="brief-cases">
          <CaseList points={brief.bullish} label="Bull case" variant="bull" />
          <CaseList points={brief.bearish} label="Bear case" variant="bear" />
        </div>
      )}

      {brief.catalysts.length > 0 && (
        <div className="brief-catalysts">
          <div className="intel-label">Catalysts</div>
          <ul className="catalyst-list">
            {brief.catalysts.map((c, i) => (
              <li key={i} className="catalyst-row">
                <span className="catalyst-what">
                  {c.what}
                  {c.citation != null && <Cite n={c.citation} prefix={SRC} />}
                </span>
                {c.whenHint && <span className="when-chip">{c.whenHint}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}

      {brief.sourceNote && <p className="brief-note">{brief.sourceNote}</p>}

      <div className="brief-sources">
        <div className="intel-label">Sources</div>
        {brief.sources.length > 0 ? (
          <SourceList sources={brief.sources} prefix={SRC} />
        ) : (
          <p className="brief-note">
            No relevant news or reference pages were found, so this brief rests on this
            market&apos;s own prices and trades.
          </p>
        )}
      </div>

      <div className="brief-foot">
        <AiNotice model={brief.model} generatedAt={brief.generatedAt} />
        <button
          className="btn-mini"
          onClick={() => void refetch()}
          disabled={isFetching}
        >
          {isFetching ? "Checking…" : "Check for updates"}
        </button>
      </div>
    </section>
  );
}

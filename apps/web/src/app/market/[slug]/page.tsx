"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useQuery, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { fmtVol, fmtDate } from "@/lib/format";
import { useAuth } from "@/auth/AuthContext";
import { useMarketStream } from "@/hooks/useMarketStream";
import type { MarketDetail } from "@meridian/contracts";
import { AnimatedNumber, AnimatedToast } from "@/components/AnimatedPrice";
import MarketChart from "@/components/MarketChart";
import TradePanel from "@/components/TradePanel";
import PositionCard from "@/components/PositionCard";
import RecentTrades from "@/components/RecentTrades";
import MarketCard from "@/components/MarketCard";
import BriefCard from "@/components/BriefCard";
import ExplainPanel from "@/components/ExplainPanel";
import { useIntelStatus } from "@/hooks/useIntelStatus";

export default function MarketDetail() {
  const params = useParams<{ slug: string }>();
  const slug = params?.slug ?? null;
  const qc = useQueryClient();
  const intelConfigured = useIntelStatus();
  const [status, setStatus] = useState<"loading" | "ready" | "missing">("loading");
  const [toast, setToastState] = useState<{ msg: string; isError: boolean } | null>(null);
  const hideTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const { data, error } = useQuery({
    queryKey: ["market", slug],
    queryFn: () => api.market(slug as string),
    enabled: !!slug,
    retry: false,
  });
  useMarketStream(slug);

  const { data: list } = useQuery({ queryKey: ["markets"], queryFn: api.markets });
  const market = data?.market;

  useEffect(() => {
    if (error) setStatus("missing");
    else if (market) setStatus("ready");
  }, [error, market]);

  const setToast = useCallback((msg: string, isError = false) => {
    if (hideTimer.current) clearTimeout(hideTimer.current);
    setToastState({ msg, isError });
    hideTimer.current = setTimeout(() => setToastState(null), 3500);
  }, []);

  useEffect(
    () => () => {
      if (hideTimer.current) clearTimeout(hideTimer.current);
    },
    [],
  );

  const onDone = useCallback(() => {
    qc.invalidateQueries({ queryKey: ["market", slug] });
    qc.invalidateQueries({ queryKey: ["markets"] });
  }, [qc, slug]);

  if (status === "missing") {
    return (
      <main className="wrap notfound">
        <h2>Market not found</h2>
        <p>This contract may have expired or never existed.</p>
        <Link className="btn btn-primary" href="/">
          Back to markets
        </Link>
      </main>
    );
  }

  if (!market) {
    return (
      <main className="wrap detail-skel" aria-busy="true" aria-label="Loading market">
        <div className="skel t1" aria-hidden="true" />
        <div className="skel t2" aria-hidden="true" />
        <div className="skel t3" aria-hidden="true" />
        <div className="skel t4" aria-hidden="true" />
      </main>
    );
  }

  const related = (list?.markets ?? [])
    .filter((m) => m.id !== market.id)
    .sort((a, b) =>
      a.category === market.category ? -1 : b.category === market.category ? 1 : 0,
    )
    .slice(0, 3);

  const up = market.change24h >= 0;
  const resolved = market.status === "resolved";
  const cancelled = market.status === "cancelled";
  const settled = resolved || cancelled;
  // status === "closed" is the server's word (sweeper transitioned it);
  // the clock check is a pre-sweep fallback for freshly expired markets
  const closed =
    !settled &&
    (market.status === "closed" ||
      new Date(market.closesAt).getTime() < Date.now());

  return (
    <main className="detail wrap">
      <Link href="/" className="back-link">
        ← All markets
      </Link>

      {resolved && (
        <div className={`banner ${market.outcome === "yes" ? "up" : "down"}`}>
          <b>Resolved {market.outcome === "yes" ? "YES" : "NO"}.</b>{" "}
          {market.outcome === "yes" ? "YES" : "NO"} shares paid $1 each;
          the other side expired worthless.
        </div>
      )}
      {cancelled && (
        <div className="banner neutral">
          <b>Cancelled.</b> This market will not resolve. Every open position
          was refunded what the trader still had in it.
        </div>
      )}
      {closed && (
        <div className="banner neutral">
          <b>Closed {fmtDate(market.closesAt)}.</b> Trading is paused —
          awaiting the creator&apos;s resolution.
          {market.autoCancelAt && (
            <>
              {" "}If it is still unresolved on {fmtDate(market.autoCancelAt)},
              it is cancelled and open positions are refunded.
            </>
          )}
        </div>
      )}

      <div className="detail-grid">
        <div className="detail-main">
          <div className="detail-head">
            <div className="chips-row">
              <span className="tag">{market.category}</span>
              <span className="tag">{market.ticker}</span>
              <span className="tag">Closes {fmtDate(market.closesAt)}</span>
              {market.creatorName && (
                <span className="tag">by {market.creatorName}</span>
              )}
            </div>
            <h1 className="detail-h1">{market.question}</h1>

            <div className="stat-row">
              <div className="stat">
                <div className="label">Yes price</div>
                <b>
                  <AnimatedNumber
                    value={market.price}
                    format={(v) => `${Math.round(v)}¢`}
                    flash
                  />
                </b>
              </div>
              <div className="stat">
                <div className="label">24h change</div>
                <b className={up ? "up" : "down"}>
                  {up ? "▲" : "▼"} {Math.abs(market.change24h)}¢
                </b>
              </div>
              <div className="stat">
                <div className="label">Volume</div>
                <b>{fmtVol(market.volumeCents)}</b>
              </div>
              <div className="stat">
                <div className="label">Traders</div>
                <b>{market.traders.toLocaleString()}</b>
              </div>
            </div>
          </div>

          <ChartCard market={market} />

          <div className="card about-card">
            <h3>About this market</h3>
            {market.description ? (
              <p>{market.description}</p>
            ) : (
              <p className="muted">No description provided.</p>
            )}
            {market.resolution && (
              <p className="res">
                <b>Resolution:</b> {market.resolution}
              </p>
            )}
          </div>

          {intelConfigured && <BriefCard slug={market.slug} settled={settled} />}

          <RecentTrades market={market} />

          {related.length > 0 && (
            <>
              <h2 className="section-title">Related markets</h2>
              <div className="related-grid">
                {related.map((m, i) => (
                  <MarketCard key={m.id} market={m} index={i} />
                ))}
              </div>
            </>
          )}
        </div>

        <aside className="side-panel">
          <TradePanel market={market} onDone={onDone} setToast={setToast} />
          <PositionCard market={market} onDone={onDone} setToast={setToast} />
          {market.isCreator && !settled && (
            <ResolveCard slug={market.slug} onDone={onDone} setToast={setToast} />
          )}
          <div className="card stats-card">
            <div className="stat-line">
              <span>Market ID</span>
              <b>{market.ticker}</b>
            </div>
            <div className="stat-line">
              <span>Created</span>
              <b>{fmtDate(market.createdAt)}</b>
            </div>
            <div className="stat-line">
              <span>Mechanism</span>
              <b>Instant fill · AMM</b>
            </div>
            <div className="stat-line">
              <span>Fee</span>
              <b>None (demo)</b>
            </div>
          </div>
        </aside>
      </div>

      <AnimatedToast
        show={toast !== null}
        message={toast?.msg ?? ""}
        isError={!!toast?.isError}
      />
    </main>
  );
}

const CHART_RANGES = [
  { id: "1h", label: "1H" },
  { id: "6h", label: "6H" },
  { id: "1d", label: "1D" },
  { id: "1w", label: "1W" },
  { id: "1m", label: "1M" },
  { id: "all", label: "ALL" },
] as const;

type ChartRangeId = (typeof CHART_RANGES)[number]["id"];

function ChartCard({ market }: { market: MarketDetail }) {
  // server-bucketed OHLCV per range; ticks patch the last candle live
  // (market.price is kept fresh by the SSE stream) instead of refetching
  const [range, setRange] = useState<ChartRangeId>("1d");
  const intelConfigured = useIntelStatus();

  // own query key (not under ["market", slug]): tick-driven invalidations
  // must not refetch three date_bin aggregations; keepPreviousData so a
  // range switch doesn't blank the chart while loading
  const { data, isPending } = useQuery({
    queryKey: ["candles", market.slug, range],
    queryFn: () => api.marketCandles(market.slug, range),
    placeholderData: keepPreviousData,
  });

  const candles = data?.candles ?? [];
  const intraday = range === "1h" || range === "6h" || range === "1d";
  const fmtTs = (t: number) =>
    intraday
      ? new Date(t * 1000).toLocaleString("en-US", {
          month: "short",
          day: "numeric",
          hour: "numeric",
        })
      : fmtDate(new Date(t * 1000).toISOString());
  const from = candles[0] != null ? fmtTs(candles[0].t) : fmtDate(market.createdAt);
  const to =
    candles[candles.length - 1] != null
      ? fmtTs(candles[candles.length - 1].t)
      : fmtDate(market.closesAt);

  return (
    <div className="card chart-card">
      <div className="chart-head">
        <div className="chart-meta">
          <span className="chart-title">Yes price</span>
          <span className="chart-range">
            {from} — {to}
          </span>
        </div>
        <div className="chips chart-ranges" role="group" aria-label="Chart time range">
          {CHART_RANGES.map((r) => (
            <button
              key={r.id}
              className={`chip chart-chip ${range === r.id ? "active" : ""}`}
              aria-pressed={range === r.id}
              onClick={() => setRange(r.id)}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>
      <MarketChart
        candles={candles}
        markers={data?.markers ?? []}
        livePrice={market.price}
        resolvedOutcome={market.outcome}
        emptyMessage={isPending ? "Loading chart…" : "No trades in this window yet."}
      />
      {intelConfigured && <ExplainPanel slug={market.slug} range={range} />}
    </div>
  );
}

const SETTLE_POLL_MS = 1000;
const SETTLE_POLL_LIMIT = 60;

function ResolveCard({
  slug,
  onDone,
  setToast,
}: {
  slug: string;
  onDone: () => void;
  setToast: (msg: string, isError?: boolean) => void;
}) {
  const [confirming, setConfirming] = useState<"yes" | "no" | "void" | null>(null);
  const [settling, setSettling] = useState(false);
  const { refreshUser } = useAuth();

  async function finish(outcome: "yes" | "no") {
    setToast(`Market resolved ${outcome.toUpperCase()}`);
    await refreshUser();
    onDone();
  }

  async function voidMarket() {
    try {
      await api.cancel(slug);
      setConfirming(null);
      setToast("Market cancelled. Open positions were refunded.");
      await refreshUser();
      onDone();
    } catch (err) {
      setToast(err instanceof Error ? err.message : "Request failed", true);
    }
  }

  async function resolve(outcome: "yes" | "no") {
    try {
      const res = await api.resolve(slug, outcome);
      if (!res.settling) {
        await finish(outcome);
        return;
      }
      // 202: the outcome is recorded durably but the worker hasn't confirmed
      // yet. Don't offer the buttons again (a second signal would overwrite
      // the first); poll until the market reads resolved.
      setConfirming(null);
      setSettling(true);
      setToast("Resolution submitted. Settlement is finishing…");
      for (let i = 0; i < SETTLE_POLL_LIMIT; i++) {
        await new Promise((r) => setTimeout(r, SETTLE_POLL_MS));
        const { market } = await api.market(slug).catch(() => ({ market: null }));
        if (market?.status === "resolved") {
          await finish(outcome);
          return;
        }
      }
      setToast("Settlement is taking longer than usual. Refresh in a minute.", true);
    } catch (err) {
      setToast(err instanceof Error ? err.message : "Request failed", true);
    }
  }

  return (
    <div className="card stats-card resolve-card">
      <div className="label card-label">Creator tools</div>
      {settling ? (
        <p className="resolve-q">
          Settling… this market will resolve shortly.
        </p>
      ) : confirming === "void" ? (
        <>
          <p className="resolve-q">
            Cancel this market as ambiguous? Every open position is refunded
            what the trader still has in it, and it can never resolve.
          </p>
          <div className="resolve-btns">
            <button className="btn-mini no" onClick={voidMarket}>
              Confirm cancel
            </button>
            <button className="btn-mini" onClick={() => setConfirming(null)}>
              Keep market
            </button>
          </div>
        </>
      ) : confirming ? (
        <>
          <p className="resolve-q">
            Pay $1 per <b>{confirming === "yes" ? "YES" : "NO"}</b> share and
            close this market?
          </p>
          <div className="resolve-btns">
            <button className="btn-mini yes" onClick={() => resolve(confirming)}>
              Confirm {confirming === "yes" ? "YES" : "NO"}
            </button>
            <button className="btn-mini" onClick={() => setConfirming(null)}>
              Cancel
            </button>
          </div>
        </>
      ) : (
        <div className="resolve-btns">
          <button className="btn-mini yes" onClick={() => setConfirming("yes")}>
            Resolve YES
          </button>
          <button className="btn-mini no" onClick={() => setConfirming("no")}>
            Resolve NO
          </button>
          <button className="btn-mini" onClick={() => setConfirming("void")}>
            Void &amp; refund
          </button>
        </div>
      )}
    </div>
  );
}

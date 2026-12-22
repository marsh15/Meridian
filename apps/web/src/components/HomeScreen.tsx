"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { fmtVol } from "@/lib/format";
import { homeHref } from "@/lib/homeUrl";
import { usePref } from "@/lib/prefs";
import { useAuth } from "@/auth/AuthContext";
import { isDialogOpen } from "@/hooks/useHotkeys";
import { useMarketSearch } from "@/hooks/useMarketSearch";
import { useMarketsStream, useStreamLive } from "@/hooks/useMarketStream";
import MarketCard from "@/components/MarketCard";
import QueryError from "@/components/QueryError";
import CreateMarketModal from "@/components/CreateMarketModal";

function SkeletonGrid() {
  return (
    <div className="markets-grid" aria-busy="true" aria-label="Loading markets">
      {Array.from({ length: 6 }).map((_, i) => (
        <div className="card skel-card" key={i} aria-hidden="true">
          <div className="skel" />
          <div className="skel" />
          <div className="skel" />
          <div className="skel" />
        </div>
      ))}
    </div>
  );
}

const URL_DELAY_MS = 300; // typing: Safari refuses rapid history writes

export function HomeFromUrl() {
  const params = useSearchParams();
  return (
    <HomeScreen
      cat={params.get("category") ?? "All"}
      urlQuery={params.get("q") ?? ""}
      asksNew={params.get("new") === "1"}
    />
  );
}

export default function HomeScreen({
  cat,
  urlQuery,
  asksNew,
}: {
  cat: string;
  urlQuery: string;
  /** /?new=1 — the palette and the empty categories page link here */
  asksNew: boolean;
}) {
  const { user, ready, modal, openAuth } = useAuth();
  const [query, setQuery] = useState(urlQuery);
  const [shortcuts] = usePref("shortcuts");
  const [showCreate, setShowCreate] = useState(false);
  const searchRef = useRef<HTMLInputElement>(null);

  /* the text this page last put in the URL; anything else there came from
     Back, Forward or a link, and wins over the box */
  const written = useRef(urlQuery);
  useEffect(() => {
    if (urlQuery === written.current) return;
    written.current = urlQuery;
    setQuery(urlQuery);
  }, [urlQuery]);

  useEffect(() => {
    const q = query.trim();
    if (q === written.current) return;
    const t = setTimeout(() => {
      written.current = q;
      window.history.replaceState(null, "", homeHref({ category: cat, q }));
    }, URL_DELAY_MS);
    return () => clearTimeout(t);
  }, [query, cat]);

  /* a category is a step the reader can go Back from; typing is not */
  function pickCategory(category: string, q = query) {
    written.current = q.trim();
    setQuery(q);
    const href = homeHref({ category, q });
    if (href !== `${window.location.pathname}${window.location.search}`)
      window.history.pushState(null, "", href);
  }

  /* signed out, "New market" goes through sign-up first and then carries on
     to the form; closing sign-up drops the intent */
  const wantsCreate = useRef(false);
  const startCreate = useCallback(() => {
    if (user) return setShowCreate(true);
    wantsCreate.current = true;
    openAuth("signup");
  }, [user, openAuth]);

  useEffect(() => {
    if (!wantsCreate.current || modal) return;
    wantsCreate.current = false;
    if (user) setShowCreate(true);
  }, [user, modal]);

  useEffect(() => {
    if (!asksNew || !ready) return;
    window.history.replaceState(null, "", homeHref({ category: cat, q: written.current }));
    startCreate();
  }, [asksNew, ready, cat, startCreate]);

  const { markets, isLoading, isError, error, refetch, partial, hasMore, loadMore, loadingMore } =
    useMarketSearch(query, cat === "All" ? "" : cat);
  /* exchange-wide: the paged list only knows its own page */
  const { data: index } = useQuery({ queryKey: ["categories"], queryFn: api.categories });
  useMarketsStream(true); // live prices on cards + tape
  const streamLive = useStreamLive();

  /* "/" focuses search from anywhere — keyboard actions skip animation */
  useEffect(() => {
    if (!shortcuts) return;
    function onKey(e: KeyboardEvent) {
      if (isDialogOpen()) return;
      if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey) return;
      const el = document.activeElement;
      const typing =
        el instanceof HTMLElement &&
        (el.tagName === "INPUT" ||
          el.tagName === "TEXTAREA" ||
          el.tagName === "SELECT" ||
          el.isContentEditable);
      if (typing) return;
      e.preventDefault();
      searchRef.current?.focus();
      searchRef.current?.select();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [shortcuts]);

  const cats = useMemo(
    () => ["All", ...(index?.categories ?? []).map((c) => c.name)],
    [index],
  );

  const totals = useMemo(() => {
    if (!index) return null;
    return {
      count: index.categories.reduce((s, c) => s + c.count, 0),
      volume: index.categories.reduce((s, c) => s + c.volumeCents, 0),
      traders: index.categories.reduce((s, c) => s + c.traders, 0),
    };
  }, [index]);

  return (
    <main>
      <section className="hero">
        <div className="wrap">
          <div className="hero-eyebrow">
            <span
              className={`live-dot ${streamLive ? "" : "off"}`}
              aria-hidden="true"
            />
            <span className="label">
              {!streamLive
                ? "Reconnecting prices…"
                : totals
                  ? `${totals.count} markets · ${fmtVol(totals.volume)} traded · ${totals.traders.toLocaleString()} traders`
                  : "Loading markets…"}
            </span>
          </div>

          <h1 className="hero-h1">
            Trade on what <span className="grad">happens next.</span>
          </h1>
          <p className="hero-sub">
            Buy Yes or No on elections, economics, crypto, science and
            culture — or open a market of your own. Instant fills, prices
            set by the crowd.
          </p>

          <div className="search-box">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <circle cx="6.5" cy="6.5" r="4.5" stroke="currentColor" strokeWidth="1.6" />
              <path d="M10 10l4 4" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
            </svg>
            <input
              ref={searchRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder='Search markets — try "Fed", "Bitcoin", "Super Bowl"…'
              aria-label="Search markets"
              type="text"
              enterKeyHint="search"
              autoComplete="off"
              maxLength={100}
            />
            {query === "" ? shortcuts && (
              <span className="search-kbd" aria-hidden="true">
                /
              </span>
            ) : (
              <button
                className="search-clear"
                onClick={() => {
                  setQuery("");
                  searchRef.current?.focus();
                }}
                aria-label="Clear search"
              >
                <svg viewBox="0 0 12 12" fill="none" aria-hidden="true">
                  <path
                    d="M2 2l8 8M10 2l-8 8"
                    stroke="currentColor"
                    strokeWidth="1.6"
                    strokeLinecap="round"
                  />
                </svg>
              </button>
            )}
          </div>
        </div>
      </section>

      <section className="wrap">
        <div className="section-head">
          <div>
            <h2 className="section-title">Markets</h2>
            <p className="section-sub">A price of 60¢ means the crowd sees a 60% chance · every trade moves it</p>
          </div>
          <button
            className="btn btn-primary btn-new-market"
            onClick={startCreate}
          >
            + New market
          </button>
        </div>

        <div className="market-toolbar">
          <div className="chips" role="group" aria-label="Filter markets">
            {cats.map((c) => (
              <button
                key={c}
                className={`chip ${cat === c ? "active" : ""}`}
                onClick={() => pickCategory(c)}
                aria-pressed={cat === c}
              >
                {c}
              </button>
            ))}
          </div>
          {markets && (
            <span className="result-count" aria-live="polite">
              {partial && markets.length === 0
                ? "Searching…"
                : `${markets.length}${partial ? "+" : ""} ${
                    markets.length === 1 && !partial ? "market" : "markets"
                  }`}
            </span>
          )}
        </div>

        {isLoading ? (
          <SkeletonGrid />
        ) : isError ? (
          <QueryError what="markets" error={error} onRetry={() => refetch()} />
        ) : markets && markets.length > 0 ? (
          <>
            <div className="markets-grid">
              {markets.map((m, i) => (
                <MarketCard key={m.id} market={m} index={i} />
              ))}
            </div>
            {hasMore && (
              <div className="load-more">
                <button className="btn-ghost" onClick={loadMore} disabled={loadingMore}>
                  {loadingMore ? "Loading…" : "Show more markets"}
                </button>
              </div>
            )}
          </>
        ) : partial ? (
          <SkeletonGrid />
        ) : (
          <div className="empty-state">
            {query === "" && cat === "All" ? (
              <>
                <b>No markets yet.</b> Open the first one yourself.
              </>
            ) : (
              <>
                <b>
                  No markets match
                  {query.trim() && <> “{query.trim()}”</>}
                  {cat !== "All" && <> in {cat}</>}.
                </b>{" "}
                Try a different search or category, or open one yourself.
              </>
            )}
            {(query !== "" || cat !== "All") && (
              <div className="empty-actions">
                <button
                  className="btn-ghost"
                  onClick={() => pickCategory("All", "")}
                >
                  Clear search and filters
                </button>
              </div>
            )}
          </div>
        )}
      </section>

      {showCreate && <CreateMarketModal onClose={() => setShowCreate(false)} />}
    </main>
  );
}

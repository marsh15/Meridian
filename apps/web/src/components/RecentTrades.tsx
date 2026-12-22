"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { api } from "@/lib/api";
import { timeAgo, fmtMoney } from "@/lib/format";
import { withFreshPage, withOlderPage, type TradeFeed } from "@/lib/tradeFeed";
import type { MarketDetail } from "@meridian/contracts";

function TraderName({ id, name, className }: { id?: number; name: string; className: string }) {
  if (id === undefined) return <span className={className}>{name}</span>;
  return (
    <Link className={`${className} trader-link`} href={`/u/id/${id}`}>
      {name}
    </Link>
  );
}

const firstPage = (m: MarketDetail): TradeFeed => ({
  trades: m.trades ?? [],
  nextBefore: m.tradesNextBeforeId,
});

export default function RecentTrades({ market }: { market: MarketDetail }) {
  // older pages are walked on request; the embedded page is the newest window
  // and refreshes with the market query
  const [feed, setFeed] = useState<TradeFeed>(() => firstPage(market));
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const slugRef = useRef(market.slug);

  useEffect(() => {
    const sameMarket = slugRef.current === market.slug;
    slugRef.current = market.slug;
    if (!sameMarket) setFailed(false);
    setFeed((f) => (sameMarket ? withFreshPage(f, firstPage(market)) : firstPage(market)));
  }, [market]);

  const { trades, nextBefore } = feed;
  const holders = market.holders ?? [];

  async function showMore() {
    if (loading || nextBefore == null) return;
    const slugAtRequest = market.slug;
    setLoading(true);
    setFailed(false);
    try {
      const page = await api.marketTrades(slugAtRequest, nextBefore);
      // navigated to another market while the page loaded — appending here
      // would mix market A's trades into market B's list
      if (slugRef.current !== slugAtRequest) return;
      setFeed((f) => withOlderPage(f, { trades: page.trades, nextBefore: page.nextBeforeId }));
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="card about-card trades-card">
      <div className="trades-cols">
        <div className="trades-list">
          <h3>Recent trades</h3>
          {trades.length === 0 && (
            <p className="trades-empty">No trades yet — be the first.</p>
          )}
          {trades.map((t) => (
            <div className="trade-row" key={t.id}>
              <span className={`tt-side ${t.side} ${t.action}`}>
                {t.action === "buy" ? "Bought" : "Sold"} {t.shares}{" "}
                {t.side === "yes" ? "YES" : "NO"}
              </span>
              <span className="tt-meta">
                @ {t.priceCents}¢ · {fmtMoney(t.amountCents)} · {timeAgo(t.at)}
              </span>
              <TraderName id={t.traderId} name={t.trader} className="tt-trader" />
            </div>
          ))}
          {nextBefore != null && (
            <div className="load-more">
              <button className="btn-mini" onClick={showMore} disabled={loading}>
                {loading ? "Loading…" : failed ? "Couldn't load more. Try again" : "Show more"}
              </button>
            </div>
          )}
        </div>

        <div className="holders-list">
          <h3>Top holders</h3>
          {holders.length === 0 && <p className="trades-empty">No open positions yet.</p>}
          {holders.map((h) => (
            <div className="holder-row" key={`${h.traderId ?? h.trader}-${h.side}`}>
              <TraderName id={h.traderId} name={h.trader} className="ht-name" />
              <b className={`ht-side ${h.side}`}>
                {Number(h.shares)} {h.side === "yes" ? "YES" : "NO"}
              </b>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

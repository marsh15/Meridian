"use client";

import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useMarketsStream } from "@/hooks/useMarketStream";
import { changeLabel } from "@/lib/format";
import { usePref } from "@/lib/prefs";

export default function TickerTape() {
  const { data } = useQuery({
    queryKey: ["markets"],
    queryFn: api.markets,
    staleTime: 30_000,
  });
  const [moving, toggleMoving] = usePref("ticker");
  useMarketsStream(true); // live prices, here and on every list of cards

  const markets = data?.markets ?? [];
  if (!markets.length) return null;
  const items = [...markets, ...markets];

  return (
    <div className={`tape ${moving ? "" : "paused"}`}>
      {/* the same markets are listed on the page; this strip is decoration */}
      <div className="tape-view" aria-hidden="true">
      <div className="tape-inner">
        {items.map((m, i) => (
          <span className="tape-item" key={`${m.id}-${i}`}>
            <span className="sym">{m.ticker}</span>
            <span className="px">{m.price}¢</span>
            <span className={`chg ${changeLabel(m.change24h).dir}`}>
              {changeLabel(m.change24h).text}
            </span>
          </span>
        ))}
      </div>
      </div>
      <button
        className="tape-toggle"
        onClick={toggleMoving}
        aria-label={moving ? "Pause the price ticker" : "Play the price ticker"}
      >
        <svg viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">
          {moving ? <path d="M2 1h3v10H2zM7 1h3v10H7z" /> : <path d="M2.5 1l8 5-8 5z" />}
        </svg>
      </button>
    </div>
  );
}

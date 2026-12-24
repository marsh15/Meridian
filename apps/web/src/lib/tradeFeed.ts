import type { Trade } from "@meridian/contracts";

export interface TradeFeed {
  trades: Trade[]; // newest first
  nextBefore: number | null; // cursor for the page after the oldest one held
}

/* Newest first by time, as the API orders them: seeded trades are backdated,
   so ids alone put old trades on top. */
function merge(a: Trade[], b: Trade[]): Trade[] {
  const byId = new Map([...a, ...b].map((t) => [t.id, t]));
  return [...byId.values()].sort(
    (x, y) => Date.parse(y.at) - Date.parse(x.at) || y.id - x.id,
  );
}

/* The market refetches while someone reads older pages. The fresh first page
   joins what is already on screen. If the two don't overlap, trades were
   missed in between, and the feed starts over instead of hiding the gap. */
export function withFreshPage(feed: TradeFeed, page: TradeFeed): TradeFeed {
  const held = new Set(feed.trades.map((t) => t.id));
  if (!page.trades.some((t) => held.has(t.id))) return page;
  return { trades: merge(feed.trades, page.trades), nextBefore: feed.nextBefore };
}

export function withOlderPage(feed: TradeFeed, page: TradeFeed): TradeFeed {
  return { trades: merge(feed.trades, page.trades), nextBefore: page.nextBefore };
}

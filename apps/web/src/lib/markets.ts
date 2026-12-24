import type { MarketCardData, MarketDetail, Tick } from "@meridian/contracts";

/* Same rule as GET /api/markets?q=: every word must appear in the question,
   ticker or category. Local and server results must agree, because the grid
   filters locally whenever the first page already holds every market. */
export function matchesQuery(
  m: Pick<MarketCardData, "question" | "ticker" | "category">,
  query: string,
): boolean {
  const hay = `${m.question} ${m.ticker} ${m.category}`.toLowerCase();
  return query
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .every((t) => hay.includes(t));
}

/* the ["market", slug] query holds the response, so the tick belongs one
   level down: spread at the top it is written where nothing reads it */
export function patchDetail(res: { market: MarketDetail }, t: Tick): { market: MarketDetail } {
  if (res.market.slug !== t.slug) return res;
  return { market: { ...res.market, ...repriced(res.market, t) } };
}

/* the day's change moves with the price, or a card contradicts itself */
function repriced(m: Pick<MarketCardData, "price" | "change24h">, t: Tick) {
  return {
    price: t.price,
    change24h: m.change24h + t.price - m.price,
    status: t.status,
    outcome: t.outcome,
  };
}

export function patchCard(m: MarketCardData, t: Tick): MarketCardData {
  return m.slug === t.slug
    ? { ...m, ...repriced(m, t) }
    : m;
}

import type { MarketCardData, Tick } from "@meridian/contracts";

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

export function patchCard(m: MarketCardData, t: Tick): MarketCardData {
  return m.slug === t.slug
    ? { ...m, price: t.price, status: t.status, outcome: t.outcome }
    : m;
}

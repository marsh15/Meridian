"use client";

import { useMemo } from "react";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { fmtVol } from "@/lib/format";
import { homeHref } from "@/lib/homeUrl";
import MarketCard from "@/components/MarketCard";
import { GridSkeleton, PageHead } from "@/components/LedgerBits";
import QueryError from "@/components/QueryError";

function catId(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, "-");
}

export default function CategoriesPage() {
  /* heaviest desks first; each shows its three biggest markets */
  const { data, error, refetch } = useQuery({
    queryKey: ["categories"],
    queryFn: api.categories,
  });
  const groups = data?.categories;

  const totals = useMemo(() => {
    if (!groups) return null;
    return {
      cats: groups.length,
      markets: groups.reduce((s, g) => s + g.count, 0),
      volume: groups.reduce((s, g) => s + g.volumeCents, 0),
    };
  }, [groups]);

  return (
    <main className="wrap page">
      <PageHead
        eyebrow="Categories"
        title="The index."
        sub={
          totals
            ? `${totals.cats} desks · ${totals.markets} markets · ${fmtVol(totals.volume)} traded across the exchange`
            : "Every market on the exchange, filed by desk."
        }
      />

      {error && !groups ? (
        <QueryError what="categories" error={error} onRetry={() => refetch()} />
      ) : !groups ? (
        <GridSkeleton label="Loading categories" />
      ) : groups.length === 0 ? (
        <div className="empty-state">
          <b>No markets yet.</b> The board is blank — open the first contract
          yourself.
          <div className="empty-actions">
            <Link className="btn btn-primary" href="/?new=1">
              Create a market
            </Link>
          </div>
        </div>
      ) : (
        <>
          <nav className="cat-index" aria-label="Jump to a category">
            {groups.map((g) => (
              <a className="cat-index-link" href={`#${catId(g.name)}`} key={g.name}>
                {g.name}
                <span className="cat-index-count">{g.count}</span>
              </a>
            ))}
          </nav>

          {groups.map((g) => (
            <section
              className="cat-section"
              id={catId(g.name)}
              aria-labelledby={`${catId(g.name)}-h`}
              key={g.name}
            >
              <div className="section-head">
                <div>
                  <h2 className="section-title" id={`${catId(g.name)}-h`}>
                    {g.name}
                  </h2>
                  <p className="section-sub">
                    {g.count} {g.count === 1 ? "market" : "markets"} ·{" "}
                    {fmtVol(g.volumeCents)} traded
                  </p>
                </div>
                <Link className="cat-all" href={homeHref({ category: g.name })}>
                  {g.count === 1 ? "See the market" : `All ${g.count} markets`}
                  <span className="vh"> in {g.name}</span>
                  <span aria-hidden="true">→</span>
                </Link>
              </div>
              <div className="related-grid cat-grid">
                {g.top.map((m, i) => (
                  <MarketCard key={m.id} market={m} index={i} />
                ))}
              </div>
            </section>
          ))}
        </>
      )}
    </main>
  );
}

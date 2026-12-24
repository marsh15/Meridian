"use client";

import { useState } from "react";
import Link from "next/link";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { fmtMoney, fmtVol } from "@/lib/format";
import { useAuth } from "@/auth/AuthContext";
import { PageHead, Pnl, TableSkeleton } from "@/components/LedgerBits";
import QueryError from "@/components/QueryError";

/* what the API ranks at most */
const PAGE = 50;
const MAX = 100;

export default function LeaderboardPage() {
  const { user } = useAuth();
  const [limit, setLimit] = useState(PAGE);
  const { data, error, refetch, isPlaceholderData } = useQuery({
    queryKey: ["leaderboard", limit],
    queryFn: () => api.leaderboard(limit),
    placeholderData: keepPreviousData,
  });

  const rows = data?.leaderboard ?? [];

  return (
    <main className="wrap page">
      <PageHead
        eyebrow="Leaderboard"
        title="The ranking sheet."
        sub="Every account starts with the same $1,000 in play money — here's who has done the most with it. Ranked by realized profit: money made on shares already sold or settled."
      />

      {error && !data ? (
        <QueryError what="the leaderboard" error={error} onRetry={() => refetch()} />
      ) : !data ? (
        <TableSkeleton rows={8} cols={5} label="Loading leaderboard" />
      ) : rows.length === 0 ? (
        <div className="empty-state">
          <b>No traders on the board yet.</b> Be the first to put points on it.
          <div className="empty-actions">
            <Link className="btn btn-primary" href="/">
              Browse markets
            </Link>
          </div>
        </div>
      ) : (
        <>
        <div className="table-scroll">
          <table className="ledger lb-ledger">
            <caption className="vh">Top {rows.length} traders by realized profit</caption>
            <thead>
              <tr>
                <th scope="col" className="rank-col">Rank</th>
                <th scope="col">Trader</th>
                <th scope="col" className="num hide-sm">Cash</th>
                <th scope="col" className="num">Realized P&amp;L</th>
                <th scope="col" className="num hide-sm">Volume</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((e, i) => {
                const you = !!user && user.id === e.id;
                return (
                  <tr key={e.id} className={you ? "row-you" : undefined}>
                    <td className={`rank${i < 3 ? ` podium-${i + 1}` : ""}`}>{i + 1}</td>
                    <th scope="row" className="ledger-market">
                      <Link
                        className="trader-link"
                        href={`/u/id/${e.id}`}
                      >
                        {e.trader}
                      </Link>
                      {you && (
                        <span className="you-tag">
                          You
                          <span className="vh"> — this is your row</span>
                        </span>
                      )}
                    </th>
                    <td className="num hide-sm">{fmtMoney(e.cashCents)}</td>
                    <td className="num">
                      <Pnl cents={e.realizedPnlCents} />
                    </td>
                    <td className="num hide-sm">{fmtVol(e.volumeCents)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        {limit < MAX && rows.length === limit && (
          <div className="load-more">
            <button className="btn-ghost" onClick={() => setLimit(MAX)}>
              Show the top {MAX}
            </button>
          </div>
        )}
        {isPlaceholderData && <p className="load-more muted">Loading more…</p>}
        </>
      )}
    </main>
  );
}

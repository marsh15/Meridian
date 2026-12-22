"use client";

/* Live prices over SSE (ADR 0004), all through the shared ref-counted
   connection in lib/sse.ts:
   - useMarketStream(slug): the market page — patches the detail cache with
     each tick; a throttled invalidation refetches trades/positions, and
     candles/brief live on their own query keys so a tick never refetches
     them (per-tick invalidation of the ["market", slug] prefix used to
     refetch 4+ queries on every trade).
   - useMarketsStream(): home page + ticker tape — patches list prices.
   - useStreamLive(): whether the global stream is connected, for the
     "reconnecting" indicator. */

import { useEffect, useState } from "react";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { TickSchema, type MarketDetail, type MarketsPage, type Tick } from "@meridian/contracts";
import { patchCard } from "@/lib/markets";
import { subscribeStream } from "@/lib/sse";
import { throttleTrailing } from "@/lib/throttle";

function onTick(e: Event, handler: (t: Tick) => void) {
  const parsed = TickSchema.safeParse(JSON.parse((e as MessageEvent).data));
  if (parsed.success) handler(parsed.data);
}

const REFETCH_INTERVAL_MS = 2_500;

export function useMarketStream(slug: string | null) {
  const qc = useQueryClient();
  useEffect(() => {
    if (!slug) return;
    // the local patch below paints the price at once; the refetch that
    // follows (trades, positions, AMM quantities for the estimate) is
    // throttled so a busy market doesn't refetch per tick, with a trailing
    // run so the last trade of a burst always lands
    const refetch = throttleTrailing(() => {
      qc.invalidateQueries({ queryKey: ["market", slug] });
      qc.invalidateQueries({ queryKey: ["markets"] });
    }, REFETCH_INTERVAL_MS);
    const unsubscribe = subscribeStream(`/api/markets/${slug}/stream`, (e) =>
      onTick(e, (t) => {
        qc.setQueryData<MarketDetail>(["market", slug], (old) =>
          old ? { ...old, price: t.price, status: t.status, outcome: t.outcome } : old,
        );
        refetch();
      }),
      // the reconnect snapshot patches the price; the chart has its own key
      { onResync: () => qc.invalidateQueries({ queryKey: ["candles", slug] }) },
    );
    return () => {
      refetch.cancel();
      unsubscribe();
    };
  }, [slug, qc]);
}

export function useMarketsStream(enabled = true) {
  const qc = useQueryClient();
  useEffect(() => {
    if (!enabled) return;
    return subscribeStream(
      "/api/stream",
      (e) =>
        onTick(e, (t) => {
          const patch = (page: MarketsPage): MarketsPage => ({
            ...page,
            markets: page.markets.map((m) => patchCard(m, t)),
          });
          qc.setQueryData<MarketsPage>(["markets"], (old) => old && patch(old));
          qc.setQueriesData<InfiniteData<MarketsPage>>(
            { queryKey: ["markets", "search"] },
            (old) => old && { ...old, pages: old.pages.map(patch) },
          );
        }),
      {
        // this stream has no snapshot: whatever ticked while it was down is
        // only in the database
        onResync: () => {
          qc.invalidateQueries({ queryKey: ["markets"] });
          qc.invalidateQueries({ queryKey: ["categories"] });
        },
      },
    );
  }, [enabled, qc]);
}

/* connected right now? */
export function useStreamLive(): boolean {
  const [live, setLive] = useState(true);
  useEffect(() => subscribeStream("/api/stream", () => {}, { onStatus: setLive }), []);
  return live;
}

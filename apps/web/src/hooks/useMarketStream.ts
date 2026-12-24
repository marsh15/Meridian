"use client";

/* Live prices over SSE (ADR 0004). Every surface listens to the one shared
   /api/stream connection (lib/sse.ts): browsers allow about six connections
   per host over HTTP/1.1, so a second stream per market tab ran out fast.
   - useMarketStream(slug): the market page. Patches the detail cache with
     each tick; trades, positions and candles follow by throttled refetch.
   - useMarketsStream(): list prices on every page. Mounted once, by the
     ticker tape in the layout; volumes follow by a delayed refetch.
   - useStreamLive(): whether the stream is connected, for the
     "reconnecting" indicator. */

import { useEffect, useState } from "react";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { TickSchema, type MarketDetail, type MarketsPage, type Tick } from "@meridian/contracts";
import { patchCard, patchDetail } from "@/lib/markets";
import { subscribeStream } from "@/lib/sse";
import { throttleTrailing } from "@/lib/throttle";

function onTick(e: Event, handler: (t: Tick) => void) {
  const parsed = TickSchema.safeParse(JSON.parse((e as MessageEvent).data));
  if (parsed.success) handler(parsed.data);
}

const DETAIL_REFETCH_MS = 2_500;
const CANDLES_REFETCH_MS = 15_000;
/* A tick carries no volume, and the list is the site's heaviest read. Every
   open tab sees the same tick, so each waits its own random while instead of
   all asking at once. The least outlasts the server's list caches (10 s), or
   the answer could still be the one from before the trade. */
const LISTS_REFETCH_MIN_MS = 12_000;
const LISTS_REFETCH_SPREAD_MS = 18_000;

export function useMarketStream(slug: string | null) {
  const qc = useQueryClient();
  useEffect(() => {
    if (!slug) return;
    const refetchDetail = () => void qc.invalidateQueries({ queryKey: ["market", slug] });
    const refetchCandles = () => void qc.invalidateQueries({ queryKey: ["candles", slug] });
    // the patch below paints the price at once; what a tick doesn't carry
    // (trades, positions, AMM quantities, chart buckets) is refetched on a
    // throttle, with a trailing run so the last trade of a burst lands
    const detail = throttleTrailing(refetchDetail, DETAIL_REFETCH_MS);
    const candles = throttleTrailing(refetchCandles, CANDLES_REFETCH_MS);
    // Read again now that ticks are arriving. A first load still under way
    // may have read the database before that, and React Query would reuse it:
    // let it finish, then read once more.
    const reread = async () => {
      const q = qc.getQueryState(["market", slug]);
      if (q?.data === undefined && q?.fetchStatus === "fetching") {
        await qc.invalidateQueries({ queryKey: ["market", slug] });
      }
      refetchDetail();
    };
    let joining = true;
    const unsubscribe = subscribeStream(
      "/api/stream",
      (e) =>
        onTick(e, (t) => {
          if (t.slug !== slug) return;
          qc.setQueryData<{ market: MarketDetail }>(
            ["market", slug],
            (old) => old && patchDetail(old, t),
          );
          detail();
          candles();
        }),
      {
        // the stream has no snapshot: read the database whenever it (re)opens
        onStatus: (live) => {
          // joining a stream already open: the page's own fetch is only
          // starting, so no tick can fall between the two
          if (live && !joining) void reread();
        },
        onResync: refetchCandles,
      },
    );
    joining = false;
    return () => {
      detail.cancel();
      candles.cancel();
      unsubscribe();
    };
  }, [slug, qc]);
}

export function useMarketsStream(enabled = true) {
  const qc = useQueryClient();
  useEffect(() => {
    if (!enabled) return;
    const refetch = () => {
      qc.invalidateQueries({ queryKey: ["markets"] });
      qc.invalidateQueries({ queryKey: ["categories"] });
    };
    let volumes: ReturnType<typeof setTimeout> | null = null;
    const refetchLater = () => {
      volumes ??= setTimeout(() => {
        volumes = null;
        refetch();
      }, LISTS_REFETCH_MIN_MS + Math.random() * LISTS_REFETCH_SPREAD_MS);
    };
    const unsubscribe = subscribeStream(
      "/api/stream",
      (e) =>
        onTick(e, (t) => {
          if (t.hidden) return refetch(); // gone from the lists, not repriced
          const patch = (page: MarketsPage): MarketsPage => ({
            ...page,
            markets: page.markets.map((m) => patchCard(m, t)),
          });
          qc.setQueryData<MarketsPage>(["markets"], (old) => old && patch(old));
          qc.setQueriesData<InfiniteData<MarketsPage>>(
            { queryKey: ["markets", "search"] },
            (old) => old && { ...old, pages: old.pages.map(patch) },
          );
          refetchLater();
        }),
      {
        // this stream has no snapshot: whatever ticked while it was down is
        // only in the database
        onResync: refetch,
      },
    );
    return () => {
      if (volumes) clearTimeout(volumes);
      unsubscribe();
    };
  }, [enabled, qc]);
}

/* connected right now? */
export function useStreamLive(): boolean {
  const [live, setLive] = useState(true);
  useEffect(() => subscribeStream("/api/stream", () => {}, { onStatus: setLive }), []);
  return live;
}

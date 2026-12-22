"use client";

/* The market grid's data. The newest page (["markets"], shared with the tape
   and the palette) usually holds every market: then filtering is local and
   instant. Once there are more markets than one page, the server filters
   and pages, and the local matches stand in while its answer loads. */

import { useEffect, useMemo, useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { matchesQuery } from "@/lib/markets";

const DEBOUNCE_MS = 250;

function useDebounced(value: string): string {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setSettled(value), DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [value]);
  return settled;
}

export function useMarketSearch(query: string, category = "") {
  const first = useQuery({ queryKey: ["markets"], queryFn: api.markets });
  const q = useDebounced(query.trim());
  const paged = first.data != null && first.data.nextCursor !== null;
  const unfiltered = q === "" && category === "";

  const remote = useInfiniteQuery({
    queryKey: ["markets", "search", category, q],
    queryFn: ({ pageParam }) => api.searchMarkets({ category, q, cursor: pageParam }),
    initialPageParam: "",
    getNextPageParam: (page) => page.nextCursor,
    enabled: paged,
    // the unfiltered search starts from the page we already have
    initialData:
      paged && unfiltered && first.data
        ? { pages: [first.data], pageParams: [""] }
        : undefined,
    initialDataUpdatedAt: first.dataUpdatedAt,
  });

  const markets = useMemo(() => {
    const settled = q === query.trim();
    if (paged && settled && remote.data) return remote.data.pages.flatMap((p) => p.markets);
    return first.data?.markets.filter(
      (m) => (!category || m.category === category) && matchesQuery(m, query),
    );
  }, [paged, q, query, category, remote.data, first.data]);

  return {
    markets,
    /* pending, not loading: offline the fetch is paused, which is not "empty" */
    isLoading: first.isPending,
    isError: markets === undefined && (first.isError || (paged && remote.isError)),
    error: first.error ?? remote.error,
    refetch: () => (first.isError ? first.refetch() : remote.refetch()),
    /* results may still grow: more pages, or the server hasn't answered */
    partial: paged && (remote.hasNextPage || remote.isLoading || q !== query.trim()),
    hasMore: paged && remote.hasNextPage,
    loadMore: () => void remote.fetchNextPage(),
    loadingMore: remote.isFetchingNextPage,
  };
}

"use client";

/* Portfolio terminal live P&L (global SSE tap, shared connection).
   Ticks for slugs the viewer doesn't hold are dropped before they ever
   reach state. Prices are patched locally: the portfolio is refetched only
   when a held market settles, because that pays the position out. */

import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { TickSchema } from "@meridian/contracts";
import { useAuth } from "@/auth/AuthContext";
import { subscribeStream } from "@/lib/sse";

export interface LiveTick {
  price: number; // yes price, in cents
  status: string;
  outcome: string | null;
  at: number; // Date.now() of receipt — keys the flash animation
  dir: "up" | "down" | null; // vs the previous tick for this slug
}

export function useTickSubscriptions(slugs: readonly string[] | null) {
  const [ticks, setTicks] = useState<Record<string, LiveTick>>({});
  const qc = useQueryClient();
  const { refreshUser } = useAuth();
  const held = useRef<ReadonlySet<string>>(new Set());

  /* the held set moves with the data; the connection does not */
  useEffect(() => {
    held.current = new Set(slugs ?? []);
  }, [slugs]);

  const enabled = slugs != null;

  useEffect(() => {
    if (!enabled) return;
    const listener = (e: Event) => {
      let raw: unknown;
      try {
        raw = JSON.parse((e as MessageEvent).data);
      } catch {
        return;
      }
      const parsed = TickSchema.safeParse(raw);
      if (!parsed.success) return;
      const t = parsed.data;
      if (!held.current.has(t.slug)) return;
      if (t.status === "resolved" || t.status === "cancelled") {
        void qc.invalidateQueries({ queryKey: ["portfolio"] });
        void refreshUser();
      }
      setTicks((prev) => {
        const before = prev[t.slug];
        const dir =
          before == null || t.price === before.price
            ? null
            : t.price > before.price
              ? "up"
              : "down";
        return {
          ...prev,
          [t.slug]: { price: t.price, status: t.status, outcome: t.outcome, at: Date.now(), dir },
        };
      });
    };
    return subscribeStream("/api/stream", listener, {
      // ticks were missed, perhaps a payout too: refetch, then drop the
      // overlay's pre-disconnect prices but keep what ticked meanwhile
      onResync: () => {
        const since = Date.now();
        void refreshUser();
        void qc.invalidateQueries({ queryKey: ["portfolio"] }).then(() =>
          setTicks((prev) =>
            Object.fromEntries(Object.entries(prev).filter(([, t]) => t.at >= since)),
          ),
        );
      },
    });
  }, [enabled, qc, refreshUser]);

  return ticks;
}

"use client";

import { useCallback, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useAuth } from "@/auth/AuthContext";
import { api } from "@/lib/api";
import { createOrderKeys, outcomeUnknown } from "@/lib/orderKeys";
import type { OrderResponse } from "@meridian/contracts";

export interface OrderInput {
  side: "yes" | "no";
  action: "buy" | "sell";
  dollarsCents?: number;
  shares?: number;
}

/* shared by every place that trades, and by every page of this tab */
let orderKeys: ReturnType<typeof createOrderKeys> | null = null;

/* One order at a time, for every place that trades (the panel, "Sell all").
   `busy` is for rendering; the ref is the actual guard, because a
   double-click fires both handlers before the next render. */
export function useOrder(
  slug: string,
  setToast: (msg: string, isError?: boolean) => void,
) {
  const { user, setBalanceCents, refreshUser } = useAuth();
  const userId = user?.id;
  const qc = useQueryClient();
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);

  const place = useCallback(
    async (input: OrderInput): Promise<OrderResponse | null> => {
      if (inFlight.current) return null;
      inFlight.current = true;
      setBusy(true);
      const keys = (orderKeys ??= createOrderKeys());
      const order = JSON.stringify([userId, slug, input]);
      const { key, retry } = keys.keyFor(order);
      try {
        const res = await api.order(slug, input, key);
        keys.filled(order);
        // Show the new balance at once, then confirm it: a payout may have
        // landed after this fill, and a replay carries the balance of old.
        if (!retry) setBalanceCents(res.balanceCents);
        void refreshUser();
        for (const queryKey of [["market", slug], ["markets"], ["candles", slug], ["portfolio"]]) {
          void qc.invalidateQueries({ queryKey });
        }
        return res;
      } catch (err) {
        keys.refused(order, err);
        setToast(
          outcomeUnknown(err)
            ? "No answer from the exchange. If you try this same order again, it can't fill twice."
            : (err as Error).message,
          true,
        );
        return null;
      } finally {
        inFlight.current = false;
        setBusy(false);
      }
    },
    [slug, userId, qc, setBalanceCents, refreshUser, setToast],
  );

  return { place, busy };
}

import { ApiError } from "./api";
import { idempotencyKey } from "./safeUrl";

/* Which Idempotency-Key an order goes out with.

   When a request ends without the exchange's own verdict (dropped
   connection, a proxy's 502/504), the order may still have filled. Sending
   it again must then repeat the SAME key, so the server returns the first
   fill instead of trading twice.

   Every order waiting for a verdict keeps its own key: placing another order
   in between, or reloading the page, must not forget the first. After
   KEEP_MS the same order counts as a new one.

   Only a fill or a 400 ends a key: the exchange looks the key up before it
   refuses an order, so a 400 proves the earlier attempt didn't fill. A 401
   or 429 is answered before that lookup and proves nothing. Keeping a key
   that was never used is harmless. */
export const KEEP_MS = 10 * 60_000;
const STORE = "meridian:unanswered-orders";

type Pending = Record<string, { key: string; at: number }>;

export function createOrderKeys({
  newKey = idempotencyKey,
  now = Date.now,
  storage = () => window.sessionStorage,
}: {
  newKey?: () => string;
  now?: () => number;
  storage?: () => Pick<Storage, "getItem" | "setItem">;
} = {}) {
  let pending: Pending = {};
  try {
    pending = JSON.parse(storage().getItem(STORE) ?? "{}") as Pending;
  } catch {
    // storage blocked or unreadable: keys last as long as the page
  }

  function save() {
    try {
      storage().setItem(STORE, JSON.stringify(pending));
    } catch {
      // as above
    }
  }

  function forget(order: string) {
    delete pending[order];
    save();
  }

  return {
    /** `order` names the account, market and order. `retry`: the key was
        already sent once, so the answer may be a replay. */
    keyFor(order: string): { key: string; retry: boolean } {
      for (const [o, p] of Object.entries(pending)) {
        if (now() - p.at > KEEP_MS) delete pending[o];
      }
      const retry = order in pending;
      pending[order] ??= { key: newKey(), at: now() };
      save(); // before sending: the page may not live to see the answer
      return { key: pending[order].key, retry };
    },
    filled: forget,
    refused(order: string, err: unknown): void {
      if (err instanceof ApiError && err.status === 400) forget(order);
    },
  };
}

/** Did the request fail without the exchange answering it? */
export function outcomeUnknown(err: unknown): boolean {
  return !(err instanceof ApiError) || err.status === 0 || err.status >= 500;
}

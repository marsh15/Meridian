import { ApiError } from "./api";
import { idempotencyKey } from "./safeUrl";

/* One idempotency key per intended order. When an order gets no answer (the
   connection dropped, the server failed) it may still have filled, so the
   same order sent again must carry the same key: the API then returns the
   first fill instead of buying twice. Any definite answer retires the key. */
export function createOrderKeys(newKey: () => string = idempotencyKey) {
  let open: { order: string; key: string } | null = null;
  return {
    keyFor(body: object): string {
      const order = JSON.stringify(body);
      if (open?.order !== order) open = { order, key: newKey() };
      return open.key;
    },
    settled(err?: unknown) {
      const unknownOutcome = err !== undefined && !(err instanceof ApiError && err.status >= 400 && err.status < 500);
      if (!unknownOutcome) open = null;
    },
  };
}

export function orderErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    return err.status === 0 || err.status >= 500
      ? `${err.message} Sending the same order again won't fill it twice.`
      : err.message;
  }
  return "The order's result couldn't be read. Check your position before trying again.";
}

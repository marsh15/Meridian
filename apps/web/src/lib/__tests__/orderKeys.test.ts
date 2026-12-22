import { describe, expect, it } from "vitest";
import { ApiError, isNotFound, shouldRetry } from "@/lib/api";
import { createOrderKeys, KEEP_MS, outcomeUnknown } from "@/lib/orderKeys";

function setup(stored = new Map<string, string>()) {
  let n = stored.size ? 100 : 0;
  const clock = { now: 0 };
  const keys = createOrderKeys({
    newKey: () => `k${++n}`,
    now: () => clock.now,
    storage: () => ({
      getItem: (k) => stored.get(k) ?? null,
      setItem: (k, v) => void stored.set(k, v),
    }),
  });
  return { keys, clock, stored };
}
const offline = new ApiError(0, "offline");

describe("order idempotency keys", () => {
  it.each([
    ["a dropped connection", offline],
    ["a proxy timeout", new ApiError(504, "")],
    ["a rate limit", new ApiError(429, "")],
    ["an expired session", new ApiError(401, "")],
  ])("repeats the key after %s", (_, err) => {
    const { keys } = setup();
    expect(keys.keyFor("buy 10")).toEqual({ key: "k1", retry: false });
    keys.refused("buy 10", err);
    expect(keys.keyFor("buy 10")).toEqual({ key: "k1", retry: true });
  });

  it("takes a new key after a fill or a refusal", () => {
    const { keys } = setup();
    keys.keyFor("buy 10");
    keys.filled("buy 10");
    expect(keys.keyFor("buy 10").key).toBe("k2");
    keys.refused("buy 10", new ApiError(400, "Not enough balance."));
    expect(keys.keyFor("buy 10").key).toBe("k3");
  });

  it("remembers an unanswered order while others are placed", () => {
    const { keys } = setup();
    keys.keyFor("buy 10");
    keys.refused("buy 10", offline);
    expect(keys.keyFor("buy 20")).toEqual({ key: "k2", retry: false });
    keys.filled("buy 20");
    expect(keys.keyFor("buy 10")).toEqual({ key: "k1", retry: true });
  });

  it("remembers it across a reload, but not forever", () => {
    const { keys, stored } = setup();
    keys.keyFor("buy 10"); // the page went away mid-request
    const { keys: reloaded, clock } = setup(stored);
    expect(reloaded.keyFor("buy 10")).toEqual({ key: "k1", retry: true });
    clock.now = KEEP_MS + 1;
    expect(reloaded.keyFor("buy 10").retry).toBe(false);
  });

  it("works when storage is blocked", () => {
    const keys = createOrderKeys({ newKey: () => "k", storage: () => { throw new Error("blocked"); } });
    expect(keys.keyFor("buy 10").retry).toBe(false);
    expect(keys.keyFor("buy 10").retry).toBe(true);
  });
});

describe("error classification", () => {
  it("retries only what can change", () => {
    expect(shouldRetry(0, new ApiError(0, "offline"))).toBe(true);
    expect(shouldRetry(4, new ApiError(502, ""))).toBe(true);
    expect(shouldRetry(5, new ApiError(502, ""))).toBe(false);
    expect(shouldRetry(0, new ApiError(404, ""))).toBe(false);
    expect(shouldRetry(0, new ApiError(429, ""))).toBe(false);
    expect(shouldRetry(0, new Error("bad shape"))).toBe(false);
  });

  it("only a 404 means the thing doesn't exist", () => {
    expect(isNotFound(new ApiError(404, ""))).toBe(true);
    expect(isNotFound(new ApiError(500, ""))).toBe(false);
    expect(isNotFound(new TypeError())).toBe(false);
  });

  it("an order without the exchange's verdict may have filled", () => {
    expect(outcomeUnknown(new ApiError(0, "offline"))).toBe(true);
    expect(outcomeUnknown(new ApiError(502, ""))).toBe(true);
    expect(outcomeUnknown(new ApiError(400, ""))).toBe(false);
  });
});

import { describe, expect, it } from "vitest";
import { ApiError } from "@/lib/api";
import { createOrderKeys, orderErrorMessage } from "@/lib/orderKeys";

const make = () => {
  let n = 0;
  return createOrderKeys(() => `k${++n}`);
};
const order = { side: "yes", action: "buy", dollarsCents: 1000 };

describe("order idempotency keys", () => {
  it("gives a repeat after a fill its own key: it is a second order", () => {
    const keys = make();
    expect(keys.keyFor(order)).toBe("k1");
    keys.settled();
    expect(keys.keyFor(order)).toBe("k2");
  });

  it.each([new ApiError(0, "offline"), new ApiError(502, "x"), new Error("unreadable")])(
    "keeps the key when the outcome is unknown (%s)",
    (err) => {
      const keys = make();
      keys.keyFor(order);
      keys.settled(err);
      expect(keys.keyFor(order)).toBe("k1");
    },
  );

  it("changes the key when the order changes or was refused", () => {
    const keys = make();
    keys.keyFor(order);
    keys.settled(new ApiError(0, "offline"));
    expect(keys.keyFor({ ...order, dollarsCents: 2000 })).toBe("k2");
    keys.settled(new ApiError(400, "Insufficient balance."));
    expect(keys.keyFor({ ...order, dollarsCents: 2000 })).toBe("k3");
  });

  it("promises no double fill only when the key protects it", () => {
    expect(orderErrorMessage(new ApiError(0, "Offline."))).toContain("won't fill it twice");
    expect(orderErrorMessage(new ApiError(400, "Insufficient balance."))).toBe(
      "Insufficient balance.",
    );
  });
});

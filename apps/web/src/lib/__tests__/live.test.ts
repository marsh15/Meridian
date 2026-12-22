import { afterEach, describe, expect, it, vi } from "vitest";
import type { MarketDetail, Tick } from "@meridian/contracts";
import { comboFor } from "@/hooks/useHotkeys";
import { patchDetail } from "@/lib/markets";

describe("patchDetail", () => {
  const res = { market: { slug: "a", price: 50, status: "open", outcome: null } as MarketDetail };
  const tick = { slug: "a", price: 64, status: "resolved", outcome: "yes" } as Tick;

  it("paints the tick where the page reads it", () => {
    expect(patchDetail(res, tick).market).toMatchObject({
      price: 64,
      status: "resolved",
      outcome: "yes",
    });
  });
  it("ignores other markets' ticks", () => {
    expect(patchDetail(res, { ...tick, slug: "b" })).toBe(res);
  });
});

describe("comboFor", () => {
  afterEach(() => vi.unstubAllGlobals());
  const press = (platform: string, e: Partial<KeyboardEvent>) => {
    vi.stubGlobal("navigator", { platform, userAgent: "" });
    return comboFor(e as KeyboardEvent);
  };

  it.each([
    ["MacIntel", { key: "k", metaKey: true }, "mod+k"],
    ["Win32", { key: "k", ctrlKey: true }, "mod+k"],
    ["MacIntel", { key: "b", ctrlKey: true }, "ctrl+b"],
    ["Win32", { key: "b", altKey: true }, "alt+b"],
    ["Win32", { key: "B", shiftKey: true }, "shift+b"],
    ["Win32", { key: "/", shiftKey: true }, "/"], // "/" is Shift+7 on many layouts
    ["Win32", { key: "b" }, "b"],
  ])("%s %o is %s", (platform, e, combo) => {
    expect(press(platform, e)).toBe(combo);
  });
});

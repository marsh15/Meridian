import { afterEach, describe, expect, it, vi } from "vitest";
import type { Trade } from "@meridian/contracts";
import { fmtCloseDate } from "@/lib/format";
import { homeHref } from "@/lib/homeUrl";
import { siteUrl } from "@/lib/siteMeta";
import { withFreshPage, withOlderPage } from "@/lib/tradeFeed";

const trade = (id: number, minute = id): Trade => ({
  id, trader: "T", side: "yes", action: "buy", shares: 1, priceCents: 50, amountCents: 50,
  at: new Date(Date.UTC(2026, 0, 1, 0, minute)).toISOString(),
});
const ids = (f: { trades: Trade[] }) => f.trades.map((t) => t.id);

describe("trade feed", () => {
  it("keeps older pages when a live trade arrives", () => {
    let feed = { trades: [trade(9), trade(8)], nextBefore: 8 as number | null };
    feed = withOlderPage(feed, { trades: [trade(7), trade(6)], nextBefore: null });
    feed = withFreshPage(feed, { trades: [trade(10), trade(9)], nextBefore: 9 });
    expect(ids(feed)).toEqual([10, 9, 8, 7, 6]);
    expect(feed.nextBefore).toBeNull();
  });
  it("starts over rather than hide a gap", () => {
    const feed = { trades: [trade(2), trade(1)], nextBefore: 1 };
    const page = { trades: [trade(30), trade(29)], nextBefore: 29 };
    expect(withFreshPage(feed, page)).toBe(page);
  });
  it("orders by time, not id: seeded trades are backdated", () => {
    const feed = withOlderPage(
      { trades: [trade(1, 50)], nextBefore: 1 },
      { trades: [trade(99, 10)], nextBefore: null },
    );
    expect(ids(feed)).toEqual([1, 99]);
  });
});

describe("home links", () => {
  it("carries the filter and leaves out the defaults", () => {
    expect(homeHref({})).toBe("/");
    expect(homeHref({ category: "All", q: "  " })).toBe("/");
    expect(homeHref({ category: "Tech", q: " a&b " })).toBe("/?category=Tech&q=a%26b");
  });
});

describe("close dates", () => {
  it("shows the day the creator picked in every time zone", () => {
    const zone = process.env.TZ;
    try {
      for (const tz of ["Asia/Kolkata", "America/Los_Angeles", "UTC"]) {
        process.env.TZ = tz;
        expect(fmtCloseDate("2026-12-31T23:59:59+00:00")).toBe("Dec 31, 2026");
      }
    } finally {
      if (zone === undefined) delete process.env.TZ;
      else process.env.TZ = zone;
    }
  });
});

describe("site address for link previews", () => {
  afterEach(() => vi.unstubAllEnvs());
  it("prefers the host's own address, then the configured origin", () => {
    vi.stubEnv("RENDER_EXTERNAL_URL", "");
    vi.stubEnv("CORS_ORIGINS", "https://a.example, https://b.example");
    expect(siteUrl().origin).toBe("https://a.example");
    vi.stubEnv("RENDER_EXTERNAL_URL", "https://host.example");
    expect(siteUrl().origin).toBe("https://host.example");
  });
});

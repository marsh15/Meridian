import { expect, test } from "@playwright/test";

/* The AI panels against stubbed API answers: no model needed, and it works
   whether or not the stack under test has one configured. */

test("AI failures can be read and retried; results show facts, labels and safe sources", async ({ page }) => {
  let n = 0;
  await page.route("**/api/intel/status", (r) => r.fulfill({ json: { llmConfigured: true } }));
  await page.route("**/api/auth/me", (r) => r.fulfill({ json: { user: { id: 1, email: "a@b.co", displayName: "T", balanceCents: 100 } } }));
  await page.route("**/explain?range=1w", (r) => r.fulfill({ status: 409, json: { error: "Nothing traded and the price didn't move in this range. Try a longer one." } }));
  await page.route("**/explain?range=1d", (r) => ++n === 1
    ? r.fulfill({ status: 504, json: { error: "The AI took too long to answer. Try again." } })
    : r.fulfill({ json: { explanation: { range: "1d", narrative: "Fell on one sale [1].", confidence: "low", drivers: [], sources: [{ idx: 1, title: "A story", url: "javascript:alert(1)", publisher: "Wire", publishedAt: null }], window: { from: "2026-12-21T00:00:00Z", to: "2026-12-22T00:00:00Z" }, facts: { startPrice: 40, endPrice: 35, trades: 1, yesBoughtCents: 0, yesSoldCents: 900 }, model: "m", generatedAt: "2026-12-22T00:00:00Z" } } }));
  await page.goto("/market/btc-150k-2026");
  const box = page.locator(".explain");
  await box.getByRole("button", { name: /Explain the 1D range/ }).click();
  await expect(box.getByRole("alert")).toContainText("took too long");
  await box.getByRole("button", { name: "Try again" }).click();
  await expect(box).toContainText("Exchange data: 40¢ → 35¢ · 1 trade");
  await expect(box).toContainText("AI-generated.");
  await expect(box).toContainText("undated");
  await expect(box.locator('a[href^="javascript"]')).toHaveCount(0);
  await expect(box.locator("a.cite")).toHaveAttribute("href", "#explain-src-1");
  await page.getByRole("button", { name: "1W", exact: true }).click();
  await expect(box.locator(".explain-body")).toHaveCount(0);
  await box.getByRole("button", { name: /Explain the 1W range/ }).click();
  await expect(box.getByRole("alert")).toContainText("Try a longer one");
  await expect(box.getByRole("button", { name: "Try again" })).toHaveCount(0);
});

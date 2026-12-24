import { expect, test, type Page } from "@playwright/test";
import { account, balance, expectBalanceShown, newMarket, post, traderOnFreshMarket } from "./helpers";

const panel = (page: Page) => page.locator(".trade-card");
const owned = async (page: Page, side: "YES" | "NO") => {
  const row = page.locator(".pos-row", { has: page.getByText(side, { exact: true }) });
  return Number((await row.locator(".pos-shares").innerText()).replace(/[^\d.]/g, ""));
};

test("both sides can be bought, sold in part and sold out", async ({
  page, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  await traderOnFreshMarket(page, creator, baseURL!);
  for (const [side, label] of [["YES", "Yes"], ["NO", "No"]] as const) {
    await panel(page).getByRole("button", { name: new RegExp(`^${label} \\d+¢$`) }).click();
    await panel(page).getByRole("button", { name: "Buy", exact: true }).click();
    const start = await balance(page);
    await page.getByLabel("Trade amount in dollars").fill("100");
    await panel(page).getByRole("button", { name: `Buy ${label}`, exact: true }).click();
    await expect.poll(() => balance(page)).toBe(start - 10_000);
    await expectBalanceShown(page, start - 10_000);
    await expect(page.getByText("Your position")).toBeVisible();
    const all = await owned(page, side);

    await panel(page).getByRole("button", { name: "Sell", exact: true }).click();
    await panel(page).getByRole("button", { name: "50%" }).click();
    await panel(page).getByRole("button", { name: `Sell ${label}`, exact: true }).click();
    await expect.poll(() => owned(page, side)).toBeCloseTo(all / 2, 1);
    const half = await balance(page);
    expect(half).toBeGreaterThan(start - 10_000);
    // half the shares are left, so half of the $100 is still at risk
    const row = page.locator(".pos-row", { has: page.getByText(side, { exact: true }) });
    await expect(row).toContainText(`avg ${Math.round(10_000 / all)}¢`);

    await row.getByRole("button", { name: "Sell all" }).click();
    await expect(page.getByText("Your position")).toHaveCount(0);
    // out where it came in, less at most a cent a sale
    const end = await balance(page);
    expect(end).toBeGreaterThanOrEqual(start - 2);
    expect(end).toBeLessThanOrEqual(start);
    await expectBalanceShown(page, end);
  }
  await creator.dispose();
});

test("an order beyond the balance is stopped, on the page and by the exchange", async ({
  page, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  const { slug } = await traderOnFreshMarket(page, creator, baseURL!);
  const buy = panel(page).getByRole("button", { name: "Buy Yes", exact: true });
  await page.getByLabel("Trade amount in dollars").fill("1000.01");
  await expect(buy).toBeDisabled();
  await expect(panel(page)).toContainText("more than your balance of $1,000.00");

  // the money goes elsewhere while this page still shows the old balance
  await page.getByLabel("Trade amount in dollars").fill("900");
  await expect(buy).toBeEnabled();
  await page.route("**/api/auth/me", (r) => r.abort());
  await post(page.request, baseURL!, `/api/markets/${slug}/orders`, {
    side: "no", action: "buy", dollarsCents: 50_000,
  });
  await buy.click();
  await expect(page.getByRole("status").filter({ hasText: "Insufficient balance." })).toBeVisible();
  await page.unroute("**/api/auth/me");
  await page.reload();
  await expect(page.getByTitle("Virtual balance")).toContainText("$500.00");
  await creator.dispose();
});

test("a voided market refunds its traders and stops trading", async ({
  page, playwright, baseURL,
}) => {
  const trader = await playwright.request.newContext({ baseURL });
  await account(page.request, baseURL!, "maker");
  const { slug } = await newMarket(page.request, baseURL!);
  await account(trader, baseURL!, "holder");
  await post(trader, baseURL!, `/api/markets/${slug}/orders`, {
    side: "yes", action: "buy", dollarsCents: 12_345,
  });
  await page.goto(`/market/${slug}`);
  await page.getByRole("button", { name: "Void & refund" }).click();
  await page.getByRole("button", { name: "Keep market" }).click();
  await page.getByRole("button", { name: "Void & refund" }).click();
  await page.getByRole("button", { name: "Confirm cancel" }).click();
  await expect(page.getByText("Cancelled.", { exact: true })).toBeVisible();
  const me = await (await trader.get("/api/auth/me")).json();
  expect(me.user.balanceCents).toBe(100_000);
  const late = await trader.post(`/api/markets/${slug}/orders`, {
    headers: { Origin: baseURL! },
    data: { side: "yes", action: "buy", dollarsCents: 100 },
  });
  expect(late.status()).toBe(400);
  await trader.dispose();
});

test("the keyboard keeps its place through an order and a settlement", async ({
  page, browser, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  const { slug } = await traderOnFreshMarket(page, creator, baseURL!);
  const buy = panel(page).getByRole("button", { name: "Buy Yes", exact: true });
  await buy.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTitle("Virtual balance")).toHaveText("$950.00");
  await expect(buy).toBeFocused();
  // held down, the key repeats: still one order
  for (let i = 0; i < 4; i++) {
    await page.keyboard.down("Enter");
    await page.waitForTimeout(700);
  }
  await page.keyboard.up("Enter");
  await expectBalanceShown(page, 90_000);
  expect(await balance(page)).toBe(90_000);

  const context = await browser.newContext({ storageState: await creator.storageState() });
  const own = await context.newPage();
  await own.goto(`${baseURL}/market/${slug}`);
  await own.getByRole("button", { name: "Resolve YES" }).focus();
  await own.keyboard.press("Enter");
  await expect(own.locator(".resolve-q")).toBeFocused();
  await own.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(own.getByRole("group", { name: "Settle this market" })).toBeFocused();
  await context.close();
  await creator.dispose();
});

test("a closed market explains itself and takes no orders", async ({
  page, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  // closing is by the clock, a day away at best, so the page is told it has
  await page.route(/\/api\/markets\/will-browser-test[^/]*$/, async (route) => {
    const res = await route.fetch();
    const body = await res.json();
    body.market.status = "closed";
    body.market.closesAt = "2026-01-02T23:59:59Z";
    await route.fulfill({ response: res, json: body });
  });
  await traderOnFreshMarket(page, creator, baseURL!);
  await expect(page.locator(".banner", { hasText: "Closed Jan 2, 2026." })).toBeVisible();
  await expect(panel(page).getByRole("button", { name: "Market closed" })).toBeDisabled();
  await expect(page.getByLabel("Trade amount in dollars")).toBeDisabled();
  await expect(panel(page).getByRole("button", { name: "$100", exact: true })).toBeDisabled();
  await expect(panel(page).locator(".sum-row.total")).toContainText("You pay—");
  await expect(panel(page).locator(".trade-keys")).toHaveCount(0);
  await creator.dispose();
});

test("without a model the page works and offers no AI", async ({ page, playwright, baseURL }) => {
  const creator = await playwright.request.newContext({ baseURL });
  const calls: string[] = [];
  page.on("request", (r) => /\/(brief|explain)/.test(r.url()) && calls.push(r.url()));
  for (const status of [200, 500]) {
    await page.route("**/api/intel/status", (r) =>
      r.fulfill({ status, json: status === 200 ? { llmConfigured: false } : { error: "down" } }));
    await traderOnFreshMarket(page, creator, baseURL!);
    await expect(panel(page).getByRole("button", { name: "Buy Yes", exact: true })).toBeEnabled();
    await expect(page.locator(".explain")).toHaveCount(0);
    await expect(page.getByRole("button", { name: /brief|explain/i })).toHaveCount(0);
    await page.unroute("**/api/intel/status");
  }
  expect(calls).toEqual([]);
  await creator.dispose();
});

test.describe("on a phone", () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });

  test("sign up, trade and check the book by touch", async ({ page, playwright, baseURL }) => {
    const creator = await playwright.request.newContext({ baseURL });
    await account(creator, baseURL!, "maker");
    const { slug, question } = await newMarket(creator, baseURL!);
    await page.goto(`/market/${slug}`);
    await panel(page).getByRole("button", { name: "Sign in to trade" }).tap();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("button", { name: "Create account" }).first().tap();
    await dialog.getByLabel("Email").fill(`phone-${Date.now()}@example.com`);
    await dialog.getByLabel("Password", { exact: true }).fill("meridian-e2e");
    await dialog.locator("form .btn-primary").tap();
    await expect(dialog).toHaveCount(0);
    await expectBalanceShown(page, 100_000);

    await panel(page).getByRole("button", { name: /^No \d+¢$/ }).tap();
    await panel(page).getByRole("button", { name: "$50", exact: true }).tap();
    await panel(page).getByRole("button", { name: "Buy No", exact: true }).tap();
    await expectBalanceShown(page, 95_000);
    const overflow = () => page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth);
    expect(await overflow()).toBeLessThanOrEqual(0);

    await page.getByRole("banner").getByRole("link", { name: "Portfolio" }).tap();
    const row = page.getByRole("row", { name: new RegExp(question.slice(0, 40)) });
    await expect(row).toContainText("NO @");
    expect(await overflow()).toBeLessThanOrEqual(0);
    await row.getByRole("link").tap();
    await page.locator(".pos-row").getByRole("button", { name: "Sell all" }).tap();
    await expect(page.getByText("Your position")).toHaveCount(0);
    await expectBalanceShown(page, 99_999);
    await creator.dispose();
  });
});

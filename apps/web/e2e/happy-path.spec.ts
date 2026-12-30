import { expect, test, type Page } from "@playwright/test";

/**
 * Full happy path through the real UI, one serial flow with two accounts
 * (creators can't trade their own market, ADR 0002):
 *   creator signs up → creates a market → sees the can't-trade notice
 *   trader signs up → buys YES → sells it all → buys again
 *   creator signs back in → resolves YES
 *   trader signs back in → sees the settled balance
 * Runs against the live stack booted by the Playwright webServer
 * (repo-root `make dev` in production-build mode: Postgres + migrations +
 * seed + API + `next start`).
 */

test.describe.configure({ mode: "serial" });

const escapeRegExp = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const PASSWORD = "meridian-e2e"; // >= 6 chars

async function signUp(page: Page, name: string, email: string) {
  await page.getByRole("banner").getByRole("button", { name: "Sign in" }).click();
  const authTabs = page.getByRole("group", { name: "Authentication mode" });
  await authTabs.getByRole("button", { name: "Create account" }).click();
  await page.getByLabel("Display name").fill(name);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  // the tab button is also named "Create account" — scope to the form
  await page.locator("form").getByRole("button", { name: "Create account" }).click();
  await expect(
    page.getByRole("banner").getByRole("button", { name: "Sign out" }),
  ).toBeVisible();
  await expect(page.getByTitle("Virtual balance")).toContainText("$1,000.00");
}

async function signOut(page: Page) {
  await page.getByRole("banner").getByRole("button", { name: "Sign out" }).click();
  await expect(
    page.getByRole("banner").getByRole("button", { name: "Sign in" }),
  ).toBeVisible();
}

async function signIn(page: Page, email: string) {
  await page.getByRole("banner").getByRole("button", { name: "Sign in" }).click();
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.locator("form").getByRole("button", { name: "Sign in" }).click();
  await expect(
    page.getByRole("banner").getByRole("button", { name: "Sign out" }),
  ).toBeVisible();
}

test("a creator opens and resolves a market that a second user trades", async ({
  page,
}) => {
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  const stamp = Date.now();
  const creator = { name: `Creator ${stamp}`, email: `e2e-creator-${stamp}@example.com` };
  const trader = { name: `Trader ${stamp}`, email: `e2e-trader-${stamp}@example.com` };
  const question = `Will the Meridian e2e run from ${stamp} finish green?`;
  // the create form takes YYYY-MM-DD and requires a date after today
  const closesAt = new Date(Date.now() + 90 * 86_400_000)
    .toISOString()
    .slice(0, 10);
  let marketPath = "";

  await test.step("creator signs up via the auth modal", async () => {
    await page.goto("/");
    await signUp(page, creator.name, creator.email);
  });

  await test.step("creator creates a market via the create-market modal", async () => {
    await page.getByRole("button", { name: "+ New market" }).click();
    await expect(
      page.getByRole("dialog", { name: "Create a market" }),
    ).toBeVisible();

    await page.getByLabel("Question").fill(question);
    await page.getByLabel("Category").selectOption({ label: "Science" });
    await page.getByLabel("Close date").fill(closesAt);
    await page
      .getByLabel("Description")
      .fill("Created by the Playwright happy-path spec.");
    await page
      .getByLabel("Resolution rules")
      .fill("Resolves YES once this spec passes end to end.");
    await page.getByLabel("Opening YES price").fill("60");

    await page.getByRole("button", { name: "Open this market" }).click();

    // creating routes straight to the market page
    await expect(
      page.getByRole("heading", { level: 1, name: question }),
    ).toBeVisible();
    marketPath = new URL(page.url()).pathname;
  });

  await test.step("creator can't trade their own market", async () => {
    await expect(
      page.getByText("You created this market, so you can't trade it"),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Buy Yes", exact: true }),
    ).toHaveCount(0);
    await expect(page.getByText("Creator tools")).toBeVisible();
  });

  await test.step("trader signs up and reopens the market from the home grid", async () => {
    await signOut(page);
    await signUp(page, trader.name, trader.email);

    await page.getByRole("link", { name: "All markets" }).click();
    const card = page.getByRole("link", {
      name: new RegExp(escapeRegExp(question)),
    });
    await expect(card).toBeVisible();
    await card.click();

    await expect(
      page.getByRole("heading", { level: 1, name: question }),
    ).toBeVisible();
    await expect(page.getByText("Creator tools")).toHaveCount(0);
  });

  await test.step("trader buys $10 of YES on the market page", async () => {
    await page.getByRole("button", { name: /^Yes \d+¢$/ }).click();
    await page.getByLabel("Trade amount in dollars").fill("10");
    await page
      .getByRole("button", { name: "Buy Yes", exact: true })
      .click();

    // success toast: "Bought <shares> YES @ <price>¢"
    await expect(page.getByRole("status")).toContainText(
      /Bought [\d.]+ YES @ \d+¢/,
    );
    // $1,000 starting balance minus the $10 order
    await expect(page.getByTitle("Virtual balance")).toContainText("$990.00");
    // position card now shows the YES row
    await expect(page.getByText("Your position")).toBeVisible();
    await expect(page.getByText(/^YES$/)).toBeVisible();
  });

  await test.step("trader sells the full fractional position, then buys again", async () => {
    await page.getByRole("button", { name: "Sell", exact: true }).click();
    await page.locator(".trade-card").getByRole("button", { name: "All", exact: true }).click();
    await page.getByRole("button", { name: "Sell Yes", exact: true }).click();
    await expect(page.getByRole("status")).toContainText(/Sold [\d.]+ YES/);
    await expect(page.getByText("Your position")).toHaveCount(0);
    await expect(page.getByTitle("Virtual balance")).toContainText("$999.99");

    await page.getByRole("button", { name: "Buy", exact: true }).click();
    await page.getByLabel("Trade amount in dollars").fill("10");
    await page.getByRole("button", { name: "Buy Yes", exact: true }).click();
    await expect(page.getByTitle("Virtual balance")).toContainText("$989.99");
  });

  await test.step("creator signs back in and resolves the market YES", async () => {
    await signOut(page);
    await signIn(page, creator.email);
    await page.goto(marketPath);
    await expect(
      page.getByRole("heading", { level: 1, name: question }),
    ).toBeVisible();
    await expect(page.getByText("Creator tools")).toBeVisible();

    await page
      .getByRole("button", { name: "Resolve YES", exact: true })
      .click();
    await page
      .getByRole("button", { name: "Confirm YES", exact: true })
      .click();

    await expect(page.getByRole("status")).toContainText(
      "Market resolved YES",
    );
    await expect(page.getByText("Resolved YES.")).toBeVisible();
  });

  await test.step("trader signs back in: market settled, balance paid out", async () => {
    await signOut(page);
    await signIn(page, trader.email);
    await page.goto(marketPath);
    await expect(page.getByText("Resolved YES.")).toBeVisible();
    // trading is over: the trade panel swaps its submit for a dead button
    await expect(
      page.getByRole("button", { name: "Market resolved" }),
    ).toBeDisabled();

    await page.getByRole("link", { name: "Portfolio", exact: true }).click();
    await expect(page.getByText("No open positions.")).toBeVisible();
    await expect(page.getByTitle("Virtual balance")).toContainText(/\$1,006\.\d{2}/);
  });
  await test.step("trader reviews and confirms a reset after settlement", async () => {
    await page.getByRole("button", { name: "Reset account" }).click();
    const dialog = page.getByRole("dialog", { name: "Reset account?" });
    await expect(dialog).toContainText("wait for settlement");
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(dialog).toBeHidden();
    await page.getByRole("button", { name: "Reset account" }).click();
    await dialog.getByRole("button", { name: "Confirm reset" }).click();
    await expect(dialog).toBeHidden();
    await expect(page.getByTitle("Virtual balance")).toContainText("$1,000.00");
  });
  expect(pageErrors).toEqual([]);
});

test("mobile navigation reaches the categories index through the command palette", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  const trigger = page.getByRole("button", { name: /Search \(Command K\)/ });
  await trigger.click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await page.keyboard.press("Enter");
  await page.getByRole("option", { name: /Categories/ }).click();
  await expect(page.getByRole("heading", { name: "The index." })).toBeVisible();
  const overflow = await page.evaluate(() =>
    document.documentElement.scrollWidth > window.innerWidth
  );
  expect(overflow).toBe(false);
});

test("a second tab follows signup and logout", async ({ page, context }) => {
  const other = await context.newPage();
  await other.goto("/");
  const banner = other.getByRole("banner");
  await expect(banner.getByRole("button", { name: "Sign in" })).toBeVisible();
  await page.goto("/");
  const stamp = Date.now();
  await signUp(page, `Two Tabs ${stamp}`, `tabs-${stamp}@test.io`);
  await expect(banner.getByRole("button", { name: "Sign out" })).toBeVisible();
  await signOut(page);
  await expect(banner.getByRole("button", { name: "Sign in" })).toBeVisible();
  await expect(other.getByTitle("Virtual balance")).toHaveCount(0);
});

test("leaderboard links open the same trader by stable ID", async ({ page }) => {
  await page.goto("/leaderboard");
  const trader = page.locator("a.trader-link").first();
  await expect(trader).toHaveAttribute("href", /^\/u\/id\/\d+$/);
  const name = await trader.innerText();
  await trader.click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(name);
});

test("returning to a tab after cookie expiry clears the balance", async ({ page, context }) => {
  await page.goto("/");
  const stamp = Date.now();
  await signUp(page, `Expired ${stamp}`, `expired-${stamp}@test.io`);
  await context.clearCookies();
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByRole("banner").getByRole("button", { name: "Sign in" })).toBeVisible();
  await expect(page.getByTitle("Virtual balance")).toHaveCount(0);
});

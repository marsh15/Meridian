import { expect, test, type Page } from "@playwright/test";
import { account, PASSWORD, post, traderOnFreshMarket } from "./helpers";

const banner = (page: Page) => page.getByRole("banner");
const signedIn = (page: Page) => banner(page).getByRole("button", { name: "Sign out" });
const signedOut = (page: Page) => banner(page).getByRole("button", { name: "Sign in" });

test("a refused sign-up or sign-in says why and keeps what was typed", async ({
  page, playwright, baseURL,
}) => {
  const other = await playwright.request.newContext({ baseURL });
  const taken = await account(other, baseURL!, "taken");
  await other.dispose();
  await page.goto("/");
  await signedOut(page).click();
  const dialog = page.getByRole("dialog");
  const submit = dialog.locator("form .btn-primary");
  const email = dialog.getByLabel("Email");
  const password = dialog.getByLabel("Password", { exact: true });

  await email.fill(taken.email);
  await password.fill("not-the-password");
  await submit.click();
  await expect(dialog.getByRole("alert")).toHaveText("Wrong email or password.");
  await expect(email).toHaveValue(taken.email);

  await dialog.getByRole("button", { name: "Create account" }).first().click();
  await expect(dialog.getByRole("alert")).toHaveCount(0);
  // the browser refuses these two before anything is sent
  await email.fill("not-an-email");
  await password.fill("short");
  await submit.click();
  expect(await email.evaluate((el: HTMLInputElement) => el.validity.valid)).toBe(false);
  expect(await password.evaluate((el: HTMLInputElement) => el.validity.valid)).toBe(false);

  await email.fill(taken.email);
  await password.fill(PASSWORD);
  await submit.click();
  await expect(dialog.getByRole("alert")).toContainText("Unable to create account: the email or display name is already in use.");
  await expect(signedOut(page)).toHaveCount(1);

  // and the same dialog still works once the details are right
  await dialog.getByRole("button", { name: "Sign in" }).first().click();
  await email.fill(taken.email);
  await password.fill(PASSWORD);
  await submit.click();
  await expect(signedIn(page)).toBeVisible();

  await page.reload();
  await expect(signedIn(page)).toBeVisible();
  await signedIn(page).click();
  await expect(signedOut(page)).toBeVisible();
  await page.reload();
  await expect(signedOut(page)).toBeVisible();
});

test("a reset sells what is open and starts the book again", async ({
  page, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  const { slug, question } = await traderOnFreshMarket(page, creator, baseURL!);
  await post(page.request, baseURL!, `/api/markets/${slug}/orders`, {
    side: "no", action: "buy", dollarsCents: 20_000,
  });
  await page.goto("/portfolio");
  await expect(page.getByRole("link", { name: question })).toBeVisible();
  await expect(page.getByTitle("Virtual balance")).toContainText("$800.00");
  await page.getByRole("button", { name: "Reset account" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Confirm reset" }).click();
  await expect(page.getByTitle("Virtual balance")).toContainText("$1,000.00");
  await expect(page.getByText("No open positions.")).toBeVisible();
  await creator.dispose();
});

test("an open page follows a trade and a reset made in another tab", async ({
  page, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  const { slug, question, trader } = await traderOnFreshMarket(page, creator, baseURL!);
  const returnToTab = () =>
    page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  const cash = page.locator(".stat", { has: page.getByText("Cash", { exact: true }) }).locator("b");
  await page.goto("/portfolio");
  await expect(cash).toHaveText("$1,000.00");
  await post(page.request, baseURL!, `/api/markets/${slug}/orders`, {
    side: "yes", action: "buy", dollarsCents: 10_000,
  });
  await returnToTab();
  await expect(page.getByTitle("Virtual balance")).toHaveText("$900.00");
  await expect(cash).toHaveText("$900.00");
  await expect(page.getByRole("link", { name: question })).toBeVisible();

  await page.goto(`/u/id/${trader.id}`);
  const open = page.locator("table").getByRole("link", { name: question });
  await expect(open).toBeVisible();
  await post(page.request, baseURL!, "/api/account/reset", {});
  await returnToTab();
  await expect(page.getByTitle("Virtual balance")).toHaveText("$1,000.00");
  await expect(open).toHaveCount(0);
  await creator.dispose();
});

test("a winner's numbers agree on the portfolio, leaderboard and profile", async ({
  page, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  // a long shot that comes in: enough profit to be on the board
  const { slug, question, trader } = await traderOnFreshMarket(page, creator, baseURL!, 5);
  await post(page.request, baseURL!, `/api/markets/${slug}/orders`, {
    side: "yes", action: "buy", dollarsCents: 50_000,
  });
  await post(creator, baseURL!, `/api/markets/${slug}/resolve`, { outcome: "yes" });

  const stat = (label: string) =>
    page.locator(".stat", { has: page.getByText(label, { exact: true }) }).locator("b");
  await page.goto("/portfolio");
  const realized = await stat("Realized P&L").innerText();
  expect(realized).toMatch(/^\+\$[\d,]+\.\d{2}$/);
  // nothing is open, so everything above the starting $1,000 is the profit
  const profit = Number(realized.replace(/[^\d.]/g, ""));
  expect(profit).toBeGreaterThan(300);
  const cash = Number((await stat("Cash").innerText()).replace(/[^\d.]/g, ""));
  expect(cash - 1000).toBeCloseTo(profit, 2);

  await page.goto("/leaderboard");
  const row = page.getByRole("row", { name: new RegExp(trader.name) });
  await expect(row).toContainText(realized);
  await row.getByRole("link", { name: trader.name }).click();
  await expect(page).toHaveURL(`/u/id/${trader.id}`);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(trader.name);
  await expect(page.locator("main")).toContainText(realized);
  // from the profile on to the market it was made in
  await page.getByRole("link", { name: question }).first().click();
  await expect(page).toHaveURL(`/market/${slug}`);
  await expect(page.getByText("Resolved YES.")).toBeVisible();
  // and back to the trader from the tape
  await page.locator(".trades-card").getByRole("link", { name: trader.name }).first().click();
  await expect(page).toHaveURL(`/u/id/${trader.id}`);
  await creator.dispose();
});

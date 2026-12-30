import { expect, test } from "@playwright/test";

/* The pages anyone can read, and reporting a market. */

test("the footer leads to the public pages, at any width", async ({ page }) => {
  await page.goto("/");
  for (const name of ["How it works", "Privacy", "Contact"]) {
    await page.getByRole("contentinfo").getByRole("link", { name }).click();
    await expect(page.getByRole("heading", { level: 1, name })).toBeVisible();
    await page.setViewportSize({ width: 360, height: 740 });
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
    ).toBe(true);
    await page.setViewportSize({ width: 1280, height: 720 });
  }
});

test("a signed-in reader can report a market; a visitor is asked to sign in", async ({ page }) => {
  await page.goto("/");
  const { markets } = await (await page.request.get("/api/markets")).json();
  const { slug } = markets.at(-1);
  await page.goto(`/market/${slug}`);
  await page.getByRole("button", { name: "Report this market" }).click();
  const auth = page.getByRole("dialog");
  await expect(auth).toContainText("Sign in to report this market.");
  // the report form follows by itself once there is an account
  const id = Date.now();
  await auth.getByRole("button", { name: "Create account" }).first().click();
  await auth.getByLabel("Display name").fill(`R ${id}`);
  await auth.getByLabel("Email").fill(`report-${id}@example.com`);
  await auth.getByLabel("Password", { exact: true }).fill("meridian-e2e");
  await auth.locator("form .btn-primary").click();
  const dialog = page.getByRole("dialog", { name: "Report this market" });
  await dialog.getByLabel("What's wrong").selectOption("unclear");
  await dialog.getByLabel("Details (optional)").fill("Two readings of the question are possible.");
  await dialog.getByRole("button", { name: "Send report" }).click();
  await expect(page.getByText("Report sent. Thank you.")).toBeVisible();
  await expect(dialog).toBeHidden();
});

test("a page that breaks is reported without saying whose it was", async ({ page }) => {
  await page.addInitScript(() => {
    const format = Number.prototype.toLocaleString;
    // every page that shows money or a count uses it
    Number.prototype.toLocaleString = function (...args) {
      if (location.pathname.startsWith("/market/")) throw new RangeError(`secret ${location.pathname}`);
      return format.apply(this, args as []);
    };
  });
  const report = page.waitForRequest("**/api/client-errors");
  await page.goto("/market/btc-150k-2026");
  expect((await report).postDataJSON()).toEqual({ page: "market", error: "RangeError" });
  expect((await (await report).response())?.status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Something went wrong here" })).toBeVisible();
});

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
  await expect(page.getByRole("dialog", { name: "Sign in" })).toBeVisible();

  const id = Date.now();
  await page.request.post("/api/auth/signup", {
    data: { email: `report-${id}@example.com`, password: "meridian-e2e", displayName: `R ${id}` },
  });
  await page.goto(`/market/${slug}`);
  await expect(page.getByRole("banner").getByText(`R ${id}`)).toBeVisible();
  await page.getByRole("button", { name: "Report this market" }).click();
  const dialog = page.getByRole("dialog", { name: "Report this market" });
  await dialog.getByLabel("What's wrong").selectOption("unclear");
  await dialog.getByLabel("Details (optional)").fill("Two readings of the question are possible.");
  await dialog.getByRole("button", { name: "Send report" }).click();
  await expect(page.getByText("Report sent. Thank you.")).toBeVisible();
  await expect(dialog).toBeHidden();
});

import { expect, test } from "@playwright/test";
import { account, post, traderOnFreshMarket } from "./helpers";

test("another trader's fill and the settlement arrive live", async ({ page, playwright, baseURL }) => {
  const creator = await playwright.request.newContext({ baseURL });
  const other = await playwright.request.newContext({ baseURL });
  const { slug } = await traderOnFreshMarket(page, creator, baseURL!);
  const streams: string[] = [];
  page.on("request", (r) => {
    if (r.url().endsWith("/stream")) streams.push(new URL(r.url()).pathname);
  });
  await page.reload();

  await page.getByLabel("Trade amount in dollars").fill("10");
  await page.getByRole("button", { name: "Buy Yes", exact: true }).click();
  await expect(page.getByTitle("Virtual balance")).toContainText("$990.00");

  await account(other, baseURL!, "whale");
  const before = await page.getByRole("button", { name: /^Yes \d+¢$/ }).innerText();
  const r = await other.post(`/api/markets/${slug}/orders`, {
    headers: { Origin: baseURL! },
    data: { side: "yes", action: "buy", dollarsCents: 50_000 },
  });
  expect(r.ok(), await r.text()).toBe(true);
  await expect(page.getByRole("button", { name: /^Yes \d+¢$/ })).not.toHaveText(before);

  // the holder did nothing: banner and paid-out balance come by themselves
  const res = await creator.post(`/api/markets/${slug}/resolve`, {
    headers: { Origin: baseURL! },
    data: { outcome: "yes" },
  });
  expect(res.ok(), await res.text()).toBe(true);
  await expect(page.getByText("Resolved YES.")).toBeVisible();
  await expect(page.getByTitle("Virtual balance")).toContainText(/\$1,0\d\d\.\d{2}/);
  expect(streams).toEqual(["/api/stream"]); // one connection per page
  await Promise.all([creator.dispose(), other.dispose()]);
});

test("a card on the home page moves its price, change and volume together", async ({
  page, playwright, baseURL,
}) => {
  const creator = await playwright.request.newContext({ baseURL });
  const { slug } = await traderOnFreshMarket(page, creator, baseURL!, 30);
  await page.clock.install(); // time runs as usual until it is moved below
  await page.goto("/");
  const card = page.locator(`main a[href="/market/${slug}"]`).first();
  await expect(card).toContainText("Yes 30¢");
  await expect(card).toContainText("$0 vol");
  await expect(page.locator(".live-dot.off")).toHaveCount(0);
  const { market } = await post(page.request, baseURL!, `/api/markets/${slug}/orders`, {
    side: "yes", action: "buy", dollarsCents: 20_000,
  });
  await expect(card).toContainText(`Yes ${market.price}¢`);
  await expect(card).toContainText(`${market.price - 30}¢`);
  // volume isn't in a tick: it follows within half a minute
  await expect(card).toContainText("$0 vol");
  // with Redis the list is cached for 2 s, which the page's clock can't move
  await expect.poll(async () => {
    const { markets } = await (await page.request.get("/api/markets")).json();
    return markets.find((m: { slug: string }) => m.slug === slug).volumeCents;
  }).toBe(20_000);
  await page.clock.fastForward(30_000);
  await expect(card).toContainText("$200 vol");
  await creator.dispose();
});

import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

const PASSWORD = "meridian-e2e";
const unique = () => `${Date.now()}-${Math.floor(Math.random() * 1e6)}`;

async function account(api: APIRequestContext, baseURL: string, label: string) {
  const id = unique();
  const r = await api.post("/api/auth/signup", {
    headers: { Origin: baseURL },
    data: { email: `${label}-${id}@example.com`, password: PASSWORD, displayName: `${label} ${id}` },
  });
  expect(r.ok(), await r.text()).toBe(true);
}

/** A market made by someone else, and a signed-in page that may trade it. */
async function traderOnFreshMarket(page: Page, creator: APIRequestContext, baseURL: string) {
  await account(creator, baseURL, "maker");
  const r = await creator.post("/api/markets", {
    headers: { Origin: baseURL },
    data: {
      question: `Will live test ${unique()} pass today?`,
      category: "Science",
      closesAt: new Date(Date.now() + 30 * 86_400_000).toISOString().slice(0, 10),
      initialYes: 50,
    },
  });
  expect(r.ok(), await r.text()).toBe(true);
  const slug: string = (await r.json()).market.slug;
  await account(page.request, baseURL, "trader");
  await page.goto(`/market/${slug}`);
  await expect(page.getByTitle("Virtual balance")).toContainText("$1,000.00");
  return slug;
}

test("another trader's fill and the settlement arrive live", async ({ page, playwright, baseURL }) => {
  const creator = await playwright.request.newContext({ baseURL });
  const other = await playwright.request.newContext({ baseURL });
  const slug = await traderOnFreshMarket(page, creator, baseURL!);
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

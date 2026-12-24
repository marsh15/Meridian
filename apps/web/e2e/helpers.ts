import { expect, type APIRequestContext, type Page } from "@playwright/test";

export const PASSWORD = "meridian-e2e";
const unique = () => `${Date.now()}-${Math.floor(Math.random() * 1e6)}`;

/** Sign up through the API; `api` keeps the session cookie. */
export async function account(api: APIRequestContext, baseURL: string, label: string) {
  const id = unique();
  const email = `${label}-${id}@example.com`;
  const r = await api.post("/api/auth/signup", {
    headers: { Origin: baseURL },
    data: { email, password: PASSWORD, displayName: `${label} ${id}` },
  });
  expect(r.ok(), await r.text()).toBe(true);
  const { user } = await r.json();
  return { email, id: user.id as number, name: user.displayName as string };
}

export async function post(api: APIRequestContext, baseURL: string, path: string, data: object) {
  const r = await api.post(path, { headers: { Origin: baseURL }, data });
  expect(r.ok(), await r.text()).toBe(true);
  return r.json();
}

export async function newMarket(creator: APIRequestContext, baseURL: string, initialYes = 50) {
  const question = `Will browser test ${unique()} pass today?`;
  const { market } = await post(creator, baseURL, "/api/markets", {
    question,
    category: "Science",
    closesAt: new Date(Date.now() + 30 * 86_400_000).toISOString().slice(0, 10),
    initialYes,
  });
  return { slug: market.slug as string, question };
}

/** A market made by someone else, and a signed-in page that may trade it. */
export async function traderOnFreshMarket(
  page: Page,
  creator: APIRequestContext,
  baseURL: string,
  initialYes = 50,
) {
  await account(creator, baseURL, "maker");
  const market = await newMarket(creator, baseURL, initialYes);
  const trader = await account(page.request, baseURL, "trader");
  await page.goto(`/market/${market.slug}`);
  await expect(page.getByTitle("Virtual balance")).toContainText("$1,000.00");
  return { ...market, trader };
}

/** The exact balance the exchange holds; the header counts up to it. */
export async function balance(page: Page) {
  return (await (await page.request.get("/api/auth/me")).json()).user.balanceCents as number;
}

export async function expectBalanceShown(page: Page, cents: number) {
  const money = (cents / 100).toLocaleString("en-US", { style: "currency", currency: "USD" });
  await expect(page.getByTitle("Virtual balance")).toHaveText(money);
}

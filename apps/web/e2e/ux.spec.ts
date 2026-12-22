import { expect, test, type Page } from "@playwright/test";

/* How every screen behaves around the happy path: addresses, dialogs,
   narrow screens, lost connections and ended sessions. */

const PASSWORD = "meridian-e2e";
let n = 0;

async function newUser(page: Page) {
  const id = `${Date.now()}-${++n}`;
  await page.goto("/");
  const res = await page.request.post("/api/auth/signup", {
    data: { email: `ux-${id}@example.com`, password: PASSWORD, displayName: `UX ${id}` },
  });
  expect(res.ok()).toBe(true);
  return (await res.json()).user as { id: number; displayName: string };
}

async function openMarket(page: Page) {
  const { markets } = await (await page.request.get("/api/markets")).json();
  // the oldest: a seeded one, never a market another spec is about to resolve
  return markets.findLast((m: { status: string }) => m.status === "open") as {
    slug: string;
    question: string;
    category: string;
  };
}

const banner = (page: Page) => page.getByRole("banner");

test("a filtered home page can be shared, and Back undoes a category", async ({ page }) => {
  const market = await (async () => {
    await page.goto("/");
    return openMarket(page);
  })();
  await page.getByRole("button", { name: market.category, exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`\\?category=${market.category}$`));
  const word = market.question.split(" ")[1];
  await page.getByLabel("Search markets").fill(word);
  await expect(page).toHaveURL(new RegExp(`category=${market.category}&q=${word}`));

  await page.reload();
  await expect(page.getByLabel("Search markets")).toHaveValue(word);
  await expect(
    page.getByRole("button", { name: market.category, exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  await page.locator(".market-card").first().click();
  await expect(page.getByRole("heading", { level: 1 })).not.toContainText("happens next");
  await page.goBack();
  await expect(page.getByLabel("Search markets")).toHaveValue(word);

  await page.goBack();
  await expect(page.getByLabel("Search markets")).toHaveValue("");
  await expect(page.getByRole("button", { name: "All", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

test("a category links to its own markets", async ({ page }) => {
  await page.goto("/categories");
  await page.getByRole("link", { name: / in Crypto$/ }).click();
  await expect(page).toHaveURL(/\/\?category=Crypto$/);
  await expect(page.locator(".mc-cat").first()).toHaveText("Crypto");
  for (const label of await page.locator(".mc-cat").allTextContents())
    expect(label).toBe("Crypto");
});

test("a failed request is not reported as a missing market or trader", async ({ page }) => {
  await page.goto("/");
  const market = await openMarket(page);

  await page.goto("/market/no-such-market");
  await expect(page.getByRole("heading", { name: "Market not found" })).toBeVisible();

  // give up at once instead of riding out a cold start
  await page.route("**/api/users/id/1", (r) =>
    r.fulfill({ status: 429, json: { error: "Too many requests." } }),
  );
  await page.goto("/u/id/1");
  await expect(page.getByText("Couldn't load this profile.")).toBeVisible();
  await page.unroute("**/api/users/id/1");
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("heading", { name: "Open positions" })).toBeVisible();

  // a market already on screen survives a refresh that fails
  await page.goto(`/market/${market.slug}`);
  await expect(page.getByRole("heading", { level: 1, name: market.question })).toBeVisible();
  let refused = 0;
  await page.route(`**/api/markets/${market.slug}`, (r) => {
    refused++;
    return r.fulfill({ status: 500, body: "" });
  });
  const other = await page.context().browser()!.newContext();
  const trader = await other.newPage();
  await newUser(trader);
  await trader.request.post(`/api/markets/${market.slug}/orders`, {
    data: { side: "yes", action: "buy", dollarsCents: 500 },
  });
  await other.close();
  await expect.poll(() => refused).toBeGreaterThan(0);
  await expect(page.getByRole("heading", { level: 1, name: market.question })).toBeVisible();
});

test("an order that got no answer is retried without filling twice", async ({ page }) => {
  await newUser(page);
  const market = await openMarket(page);
  await page.goto(`/market/${market.slug}`);
  await page.getByLabel("Trade amount in dollars").fill("5000");
  await expect(page.getByText("That's more than your balance of $1,000.00.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Buy Yes", exact: true })).toBeDisabled();
  await page.getByLabel("Trade amount in dollars").fill("10");

  // the order reaches the exchange; its answer is lost on the way back
  await page.route("**/orders", async (route) => {
    await route.fetch();
    await route.abort("connectionreset");
  });
  await page.getByRole("button", { name: "Buy Yes", exact: true }).click();
  await expect(page.getByRole("status")).toContainText("can't fill twice");
  await page.unroute("**/orders");
  await page.getByRole("button", { name: "Buy Yes", exact: true }).click();
  await expect(page.getByRole("status")).toContainText(/Bought [\d.]+ YES/);
  await expect(page.getByTitle("Virtual balance")).toContainText("$990.00");
  const me = await (await page.request.get("/api/auth/me")).json();
  expect(me.user.balanceCents).toBe(99_000);
});

test("an ended session asks for a new sign-in", async ({ page }) => {
  await newUser(page);
  const market = await openMarket(page);
  await page.goto(`/market/${market.slug}`);
  await expect(banner(page).getByRole("button", { name: "Sign out" })).toBeVisible();
  await page.context().clearCookies();
  await page.getByRole("button", { name: "Buy Yes", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Sign in" });
  await expect(dialog).toContainText("Your session has ended");
  await expect(banner(page).getByRole("button", { name: "Sign out" })).toHaveCount(0);
});

test("dialogs hand focus and scrolling back", async ({ page }) => {
  await page.goto("/");
  const opener = banner(page).getByRole("button", { name: "Sign in" });
  await opener.click();
  await expect(page.getByLabel("Email")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(opener).toBeFocused();

  // sign-in opened from the palette overlaps the palette's exit
  await page.getByRole("button", { name: /^Search \(/ }).click();
  await page.getByRole("combobox").fill("sign in");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog", { name: "Command palette" })).toHaveCount(0);
  await expect(page.getByLabel("Email")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => document.body.style.overflow)).toBe("");
});

test("New market carries on after sign-up, and keeps a half-written form", async ({ page }) => {
  await page.goto("/?new=1");
  await page.getByLabel("Email").fill(`ux-new-${Date.now()}@example.com`);
  await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
  await page.locator("form").getByRole("button", { name: "Create account" }).click();
  const dialog = page.getByRole("dialog", { name: "Create a market" });
  await expect(dialog).toBeVisible();
  await expect(page).toHaveURL(/\/$/);
  await dialog.getByLabel("Question").fill("Will this draft survive a stray click?");
  await page.mouse.click(5, 400);
  await expect(dialog.getByLabel("Question")).toHaveValue(/survive/);
  await dialog.getByLabel("Close date").fill("2030-12-31");
  await expect(dialog).toContainText("Dec 31, 2030 at 23:59 UTC");
});

test("keyboard: skip link, and single-key shortcuts that can be turned off", async ({ page }) => {
  await newUser(page);
  const market = await openMarket(page);
  await page.goto(`/market/${market.slug}`);
  const no = page.getByRole("button", { name: /^No \d+¢$/ });
  await expect(no).toBeEnabled();
  await page.keyboard.press("n");
  await expect(no).toHaveAttribute("aria-pressed", "true");
  // not behind an open dialog
  await page.getByRole("button", { name: "Reset account" }).click();
  await page.keyboard.press("y");
  await page.keyboard.press("Escape");
  await expect(no).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: /Single-key shortcuts/ }).click();
  await page.keyboard.press("y");
  await expect(no).toHaveAttribute("aria-pressed", "true");

  await page.goto("/leaderboard");
  const skip = page.getByRole("link", { name: "Skip to content" });
  await skip.focus();
  await expect(skip).toBeInViewport();
  await page.keyboard.press("Enter");
  await expect(page.locator("#content")).toBeFocused();
});

test("says when the connection is gone, and when it is back", async ({ page, context }) => {
  await page.goto("/leaderboard");
  await expect(page.getByRole("table")).toBeVisible();
  await context.setOffline(true);
  await expect(page.getByText(/You're offline/)).toBeVisible();
  // a page whose data can't load is loading, not empty
  await page.getByRole("link", { name: "Categories" }).click();
  await expect(page.getByText("No markets yet.")).toHaveCount(0);
  await context.setOffline(false);
  await expect(page.getByText(/You're offline/)).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Crypto" })).toBeVisible();
});

test("no screen scrolls sideways, and each has its own title", async ({ page }) => {
  const user = await newUser(page);
  const market = await openMarket(page);
  await page.request.post(`/api/markets/${market.slug}/orders`, {
    data: { side: "no", action: "buy", dollarsCents: 2500 },
  });
  const screens: [string, string][] = [
    ["/", "Meridian — Trade on What Happens Next"],
    ["/categories", "Categories — Meridian"],
    ["/leaderboard", "Leaderboard — Meridian"],
    ["/portfolio", "Portfolio — Meridian"],
    [`/market/${market.slug}`, `${market.question} — Meridian`],
    [`/u/id/${user.id}`, `${user.displayName} — Meridian`],
  ];
  for (const width of [320, 390, 820, 1280]) {
    await page.setViewportSize({ width, height: 800 });
    for (const [path, title] of screens) {
      await page.goto(path);
      await expect(page).toHaveTitle(title);
      await expect(page.getByTitle("Virtual balance")).toBeVisible();
      await expect(page.locator(".skel")).toHaveCount(0);
      const extra = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(extra, `${path} at ${width}px`).toBeLessThanOrEqual(0);
      // tables show the figure they exist for without scrolling
      if (path === "/leaderboard" || path === "/portfolio") {
        const box = await page.getByRole("columnheader", { name: "P&L" }).boundingBox();
        expect(box!.x + box!.width, `${path} P&L at ${width}px`).toBeLessThanOrEqual(width);
      }
      // on a phone, trading comes right after the chart
      if (path.startsWith("/market/") && width < 900) {
        const top = async (css: string) => (await page.locator(css).first().boundingBox())!.y;
        expect(await top(".chart-card")).toBeLessThan(await top(".trade-card"));
        expect(await top(".trade-card")).toBeLessThan(await top(".about-card"));
      }
      // every destination and Sign out stay reachable
      await expect(banner(page).getByRole("link", { name: "Portfolio" })).toBeInViewport();
      await expect(banner(page).getByRole("button", { name: "Sign out" })).toBeInViewport();
    }
  }
});

import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "e2e",
  fullyParallel: false,
  workers: 1,
  // one retry absorbs a genuine one-off (cold DB pool, slow CI box); the
  // flow itself is deterministic against a production build
  retries: process.env.CI ? 1 : 0,
  timeout: 120_000,
  expect: {
    timeout: 15_000,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
    // `pnpm test:e2e:all`; needs `playwright install firefox webkit` once
    { name: "firefox", use: { ...devices["Desktop Firefox"] } },
    { name: "webkit", use: { ...devices["Desktop Safari"] } },
  ],
  use: {
    baseURL: "http://localhost:3001",
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
    trace: "retain-on-failure",
  },
  webServer: {
    // Repo-root orchestration: Postgres + migrations + seed + API + web,
    // with the web half as `next build && next start` (MERIDIAN_WEB=prod).
    // `next dev` compiled each route on its first request, which pushed
    // early steps past their timeouts. The readiness URL goes through the
    // /api/* rewrite, so it only turns green once the API is up as well.
    command: "MERIDIAN_WEB=prod make -C ../.. dev",
    url: "http://localhost:3001/api/health",
    reuseExistingServer: !process.env.CI,
    timeout: 480_000,
  },
});

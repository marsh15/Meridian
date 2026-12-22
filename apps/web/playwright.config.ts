import { defineConfig, devices } from "@playwright/test";

// With DATABASE_URL set (CI), the tests boot scripts/e2e-stack.sh on that
// disposable database and its own ports; otherwise the full local dev stack.
const light = !!process.env.DATABASE_URL;
const port = light ? (process.env.E2E_WEB_PORT ?? "3101") : "3001";

export default defineConfig({
  testDir: "e2e",
  fullyParallel: false,
  workers: 1,
  // one retry absorbs a genuine one-off (cold DB pool, slow CI box); the
  // flow itself is deterministic against a production build
  retries: process.env.CI ? 1 : 0,
  // a stray test.only would pass CI with one test run
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI
    ? [["list"], ["github"], ["html", { open: "never" }]]
    : "list",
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
    baseURL: `http://localhost:${port}`,
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: process.env.CI ? "retain-on-failure" : "off",
  },
  webServer: {
    // Repo-root orchestration: Postgres + migrations + seed + API + web,
    // with the web half as `next build && next start` (MERIDIAN_WEB=prod).
    // `next dev` compiled each route on its first request, which pushed
    // early steps past their timeouts. The readiness URL goes through the
    // /api/* rewrite, so it only turns green once the API is up as well.
    command: light ? "../../scripts/e2e-stack.sh" : "MERIDIAN_WEB=prod make -C ../.. dev",
    url: `http://localhost:${port}/api/health`,
    reuseExistingServer: !process.env.CI,
    timeout: 480_000,
    // the API's log lines belong next to the test that failed
    stdout: process.env.CI ? "pipe" : "ignore",
  },
});

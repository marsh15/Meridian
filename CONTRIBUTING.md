# Contributing

Thanks for looking. Meridian is a portfolio project, but issues and pull
requests are welcome.

## Setup

Prerequisites: Docker with Compose, Node.js 22 (`.nvmrc`), pnpm (the exact
version is pinned by `packageManager` in `package.json`; `corepack enable`
picks it up), and uv with Python 3.13 (`.python-version`).

```bash
pnpm install        # workspace deps (web + packages/contracts)
make dev            # Postgres, Kafka, Redis, Temporal, telemetry, migrations, seed, API, web
```

The web app is on http://localhost:3001 and the API on :8393. `make help`
lists the individual pieces. `services/api/.env.example` documents every
environment variable.

## Tests

```bash
make test        # API: pytest (needs `make db`; the Kafka tests skip without a broker)
make typecheck   # web: tsc --noEmit
make test-unit   # web: Vitest (AMM mirror against Python-engine fixtures)
make test-e2e    # web: Playwright journeys; boots the stack against a production build
cd services/api && uv run ruff check .
```

CI runs all of these, plus the production build and a boot of the Docker
image; the `release gate` check sums them up. A failed run's artifacts
(Playwright report, screenshots, traces, pytest results) are on its summary
page in GitHub Actions.

## Conventions

- Money is integer cents (BIGINT) and shares are `NUMERIC(24,10)`; never use
  floats for either. Every money movement posts balanced ledger legs
  (ADR 0007).
- API response shapes live in `packages/contracts` as Zod schemas; change
  the schema and the FastAPI response together.
- The AMM math in `apps/web/src/lib/amm.ts` mirrors the Python engine and is
  checked against shared fixtures (`scripts/gen-amm-fixtures.py`).
- Architecture decisions go in `docs/adr/` as a new numbered ADR, or as an
  amendment to the existing one they change.
- Redis, Kafka, and Temporal features must keep the single-container profile
  working (`SETTLEMENT_MODE=inline`, Redis fail-open).
- Keep changes focused, add a test for behavior you change, and describe the
  why in the pull request.

By contributing you agree your work is released under the [MIT license](LICENSE).

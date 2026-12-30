"""Prepare a remote Postgres (Aiven, or any TCP Postgres) for first deploy:
apply migrations, seed the demo world, and prove LISTEN/NOTIFY works —
that round-trip is the backbone of the SSE live prices, so it's verified
BEFORE the app is ever pointed at the database.

Run from the repo root:

    uv run --project services/api python scripts/prepare-remote-db.py

Accepts the URI in whatever shape the provider hands it (postgres:// or
postgresql://, `ssl-mode=` or `sslmode=`) from DATABASE_URL or a hidden prompt.
Never as an argument: argv is visible to every local user through `ps` and
lands in shell history, and the URI carries the database password.
"""

import asyncio
import getpass
import os
import sys
from pathlib import Path
from uuid import uuid4

REPO = Path(__file__).resolve().parent.parent


def normalize(dsn: str) -> str:
    """Provider URI → SQLAlchemy asyncpg DSN asyncpg can actually open."""
    if dsn.startswith("postgres://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgres://"):]
    elif dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://"):]
    dsn = dsn.replace("ssl-mode=", "ssl=")  # Aiven's hyphenated form
    # asyncpg takes `ssl=`, not libpq's `sslmode=` (which it rejects as a
    # connect kwarg); same requirement, driver-native spelling.
    dsn = dsn.replace("sslmode=", "ssl=")
    if "ssl=" not in dsn:
        dsn += ("&" if "?" in dsn else "?") + "ssl=require"
    return dsn


async def verify_listen_notify(raw_dsn: str) -> None:
    import asyncpg

    received = asyncio.Event()
    probe = f"meridian_probe_{uuid4().hex}"

    def on_notify(_connection, _pid, _channel, payload):
        if payload == probe:
            received.set()

    listener = await asyncpg.connect(raw_dsn)
    try:
        await listener.add_listener("meridian_deploy_probe", on_notify)
        notifier = await asyncpg.connect(raw_dsn)
        try:
            await notifier.execute("SELECT pg_notify('meridian_deploy_probe', $1)", probe)
            await asyncio.wait_for(received.wait(), timeout=5.0)
        finally:
            await notifier.close()
        print("LISTEN/NOTIFY round-trip ok")
    except TimeoutError:
        print(
            "FAIL: NOTIFY was not delivered on a direct persistent connection.\n"
            "This provider cannot back the SSE stream; use a plain TCP Postgres\n"
            "(Aiven) or a direct (non-pooled) endpoint."
        )
        sys.exit(2)
    finally:
        await listener.close()


def main() -> None:
    if len(sys.argv) > 1:
        sys.exit("No arguments: set DATABASE_URL or paste the URI at the hidden prompt.\n"
                 + (__doc__ or ""))
    supplied = os.environ.get("DATABASE_URL")
    dsn = normalize((supplied or getpass.getpass("Database URI: ")).strip())
    # app modules bind settings (and the engine) at import time
    os.environ["DATABASE_URL"] = dsn
    os.chdir(REPO / "services" / "api")
    sys.path.insert(0, str(REPO / "services" / "api"))

    from alembic.config import Config
    from app.config import settings

    from alembic import command

    command.upgrade(Config("alembic.ini"), "head")
    print("migrations applied")

    from app.seed import main as seed_main

    asyncio.run(seed_main())
    print("demo world seeded (idempotent)")

    # raw asyncpg parses `sslmode=` in the DSN query (the SQLAlchemy dialect
    # wants the `ssl=` kwarg form instead — hence normalize()'s output)
    asyncio.run(verify_listen_notify(settings.asyncpg_dsn))


if __name__ == "__main__":
    main()

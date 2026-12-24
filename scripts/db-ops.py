"""Database operations for Meridian: read-only checks, consistent backups and
restore verification (runbook: docs/database-operations.md).

Run from the repo root with the API's environment:

    uv run --project services/api python scripts/db-ops.py check
    uv run --project services/api python scripts/db-ops.py backup
    uv run --project services/api python scripts/db-ops.py verify-restore backups/<name>.dump
    uv run --project services/api python scripts/db-ops.py backups
    uv run --project services/api python scripts/db-ops.py profiles https://<app>.onrender.com

The database URI comes from DATABASE_URL or a hidden prompt, never from an
argument: argv shows up in `ps` and shell history, and the URI carries the
password. Aiven hosts require PGSSLROOTCERT (the project CA) and connect
with verify-full, the same policy as the app. The client tools (pg_dump,
pg_restore) must be the server's own major version: a newer pg_dump writes
settings the older server can't restore. They come from PG_BIN, PATH or the
usual Homebrew and Debian folders.

Nothing here writes to the source database. `check` and `backup` run in
READ ONLY transactions; `verify-restore` only ever creates and drops a local
database whose name starts with `meridian_restore`.
"""

from __future__ import annotations

import asyncio
import getpass
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

REPO = Path(__file__).resolve().parent.parent
BACKUPS = REPO / "backups"
sys.path.insert(0, str(REPO / "services" / "api"))

# Migration order; a check knows which objects each revision must have made.
REVISIONS = sorted(
    p.stem[:5] for p in (REPO / "services/api/alembic/versions").glob("m[0-9]*_*.py")
)
REQUIRED_INDEXES = {
    "m0010": ["uq_users_display_name_lower"],
    "m0011": ["ix_sessions_expires_at"],
    "m0012": ["ix_idempotency_keys_created_at", "ix_intel_artifacts_created_at",
              "ix_outbox_events_published_at"],
    "m0013": ["ix_trades_market_feed", "ix_trades_market_amount",
              "ix_price_history_market_feed", "ix_markets_created",
              "ix_outbox_events_lifecycle", "ix_ledger_entries_minted"],
    "m0014": ["ix_intel_usage_created_at", "ix_intel_usage_user"],
    "m0017": ["ix_market_reports_open", "ix_app_errors_created_at"],
}
# Session rows are bearer credentials (hashed since m0011) and disposable:
# their data is never written into a backup. A restore signs everyone out.
EXCLUDED_DATA = ["sessions"]
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


# ------------------------------- connection ---------------------------------


@dataclass(frozen=True)
class Target:
    host: str
    port: int
    user: str
    password: str
    database: str
    sslmode: str

    @property
    def is_local(self) -> bool:
        return self.host in LOCAL_HOSTS

    def describe(self) -> str:
        # never the password, and only the first label of a remote host
        host = self.host if self.is_local else self.host.split(".")[0] + ".…"
        return f"{self.database} on {host}:{self.port} (sslmode={self.sslmode})"


def parse_target(dsn: str) -> Target:
    parts = urlsplit(dsn.strip())
    scheme = parts.scheme.split("+")[0]
    if scheme not in ("postgres", "postgresql") or not parts.hostname:
        raise SystemExit("Expected a postgres:// or postgresql:// URI.")
    query = dict(parse_qsl(parts.query))
    mode = query.get("sslmode") or query.get("ssl-mode") or query.get("ssl") or "prefer"
    mode = {"true": "require", "false": "disable"}.get(mode.lower(), mode.lower())
    host = parts.hostname.lower().rstrip(".")
    if host.endswith(".aivencloud.com"):
        mode = "verify-full"
    if mode in ("verify-ca", "verify-full") and not os.environ.get("PGSSLROOTCERT"):
        raise SystemExit(f"sslmode={mode} needs PGSSLROOTCERT set to the CA file "
                         "(Aiven: the project CA, see docs/deploy.md).")
    return Target(
        host=host,
        port=parts.port or 5432,
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
        database=unquote(parts.path.lstrip("/")) or "postgres",
        sslmode=mode,
    )


def source_target() -> Target:
    dsn = os.environ.get("DATABASE_URL") or getpass.getpass("Database URI: ")
    return parse_target(dsn)


async def connect(t: Target, database: str | None = None):
    import asyncpg

    return await asyncpg.connect(
        host=t.host, port=t.port, user=t.user, password=t.password or None,
        database=database or t.database, ssl=t.sslmode,
    )


class LibpqEnv:
    """Environment for pg_dump / pg_restore: connection settings as PG*
    variables and the password in a private passfile, so neither appears in
    a command line."""

    def __init__(self, t: Target, database: str | None = None) -> None:
        self.t, self.database = t, database or t.database
        self._dir: tempfile.TemporaryDirectory[str] | None = None

    def __enter__(self) -> dict[str, str]:
        self._dir = tempfile.TemporaryDirectory(prefix="meridian-pg-")
        passfile = Path(self._dir.name) / "pgpass"
        esc = lambda s: s.replace("\\", "\\\\").replace(":", "\\:")  # noqa: E731
        passfile.write_text(":".join(esc(x) for x in (
            self.t.host, str(self.t.port), self.database, self.t.user, self.t.password)) + "\n")
        passfile.chmod(0o600)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("PG") or k == "PGSSLROOTCERT"}
        env.pop("DATABASE_URL", None)
        env.update(PGHOST=self.t.host, PGPORT=str(self.t.port), PGUSER=self.t.user,
                   PGDATABASE=self.database, PGSSLMODE=self.t.sslmode,
                   PGPASSFILE=str(passfile), PGCONNECT_TIMEOUT="15")
        return env

    def __exit__(self, *exc: object) -> None:
        if self._dir is not None:
            self._dir.cleanup()


def pg_tool(name: str, major: int) -> str:
    """The tool of exactly this major version. PG_BIN, when set, is final."""
    base = os.environ.get("PG_BIN")
    tried = [str(Path(base) / name)] if base else [
        shutil.which(name), f"/opt/homebrew/opt/postgresql@{major}/bin/{name}",
        f"/usr/local/opt/postgresql@{major}/bin/{name}", f"/usr/lib/postgresql/{major}/bin/{name}"]
    found = {p: tool_major(p) for p in tried if p and Path(p).exists()}
    for path, version in found.items():
        if version == major:
            return path
    raise SystemExit(
        f"This server is PostgreSQL {major} and needs {name} {major}; found "
        + (", ".join(f"{v} ({p})" for p, v in found.items()) or "none")
        + f". Install postgresql@{major} or point PG_BIN at its bin folder.")


def tool_major(path: str) -> int:
    out = subprocess.run([path, "--version"], capture_output=True, text=True, check=True).stdout
    return int(re.search(r"(\d+)(?:\.\d+)?", out).group(1))  # type: ignore[union-attr]


# --------------------------------- checks -----------------------------------


async def public_tables(conn) -> list[str]:
    rows = await conn.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    return [r["tablename"] for r in rows]


async def row_counts(conn) -> dict[str, int]:
    counts = {}
    for table in await public_tables(conn):
        counts[table] = await conn.fetchval(f'SELECT count(*) FROM public."{table}"')
    return counts


async def revision(conn) -> str | None:
    if not await conn.fetchval("SELECT to_regclass('public.alembic_version') IS NOT NULL"):
        return None
    return await conn.fetchval("SELECT version_num FROM alembic_version")


async def schema_inventory(conn) -> list[str]:
    """Normalized index and constraint definitions in the public schema."""
    rows = await conn.fetch("""
        SELECT tablename || ' | index ' || indexname || ' | ' || indexdef AS item
          FROM pg_indexes WHERE schemaname = 'public'
        UNION ALL
        SELECT c.conrelid::regclass::text || ' | constraint ' || c.conname || ' | '
               || pg_get_constraintdef(c.oid)
          FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
         WHERE n.nspname = 'public'
        ORDER BY 1""")
    return [r["item"] for r in rows]


async def ledger_proof(t: Target, database: str | None = None) -> dict[str, Any]:
    """The app's own reconciliation (app/ledger.py) in a READ ONLY transaction."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.ledger import reconcile

    engine = create_async_engine("postgresql+asyncpg://",
                                 async_creator=lambda: connect(t, database))
    try:
        async with AsyncSession(engine) as session, session.begin():
            await session.execute(text("SET TRANSACTION READ ONLY"))
            return await reconcile(session)
    finally:
        await engine.dispose()


def state_rules() -> list[tuple[str, str, str]]:
    """m0016's own list of (table, constraint, rule), so the two can't differ."""
    path = next((REPO / "services/api/alembic/versions").glob("m0016_*.py"))
    spec = importlib.util.spec_from_file_location("m0016", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return list(module.CHECKS)


async def data_checks(conn, rev: str | None) -> dict[str, Any]:
    found = {r["indexname"] for r in await conn.fetch(
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")}
    applied = REVISIONS[: REVISIONS.index(rev) + 1] if rev in REVISIONS else []
    missing = [ix for r in applied for ix in REQUIRED_INDEXES.get(r, []) if ix not in found]
    token_col = await conn.fetchval(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'sessions' AND column_name IN ('token', 'token_hash')")
    return {
        "revision": rev,
        "head": REVISIONS[-1],
        "pendingMigrations": [r for r in REVISIONS if r not in applied],
        "missingIndexes": missing,
        # m0010 renames all but the oldest account in each case-insensitive group
        "duplicateNameGroups": await conn.fetchval(
            "SELECT count(*) FROM (SELECT 1 FROM users GROUP BY lower(display_name) "
            "HAVING count(*) > 1) d"),
        "accountsM0010WouldRename": await conn.fetchval(
            "SELECT COALESCE(sum(n - 1), 0)::int FROM (SELECT count(*) AS n FROM users "
            "GROUP BY lower(display_name) HAVING count(*) > 1) d"),
        # any of these stops m0016 halfway through a rollout
        "rowsM0016WouldReject": {
            name: n for table, name, rule in state_rules()
            if (n := await conn.fetchval(f"SELECT count(*) FROM {table} WHERE NOT ({rule})"))},
        "houseAccounts": await conn.fetchval("SELECT count(*) FROM users WHERE is_house"),
        "reservedEmailNotHouse": await conn.fetchval(
            "SELECT count(*) FROM users WHERE NOT is_house AND "
            "(lower(email) LIKE '%@meridian.demo' OR lower(email) LIKE '%@demo.meridian')"),
        "sessionColumn": token_col,
        "expiredSessions": await conn.fetchval(
            "SELECT count(*) FROM sessions WHERE expires_at <= now()"),
    }


async def cmd_check() -> int:
    t = source_target()
    print(f"checking {t.describe()} (read only)")
    conn = await connect(t)
    try:
        async with conn.transaction(readonly=True, isolation="repeatable_read"):
            rev = await revision(conn)
            report = await data_checks(conn, rev)
            report["serverVersion"] = await conn.fetchval("SHOW server_version")
            report["tls"] = await conn.fetchval(
                "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
            report["rowCounts"] = await row_counts(conn)
            inventory = await schema_inventory(conn)
    finally:
        await conn.close()
    proof = await ledger_proof(t)
    # the details name accounts by id only, and only when something is wrong
    shown = ("balanced", "entryCount", "userProjectionMatches") + (
        () if proof["balanced"] else ("unbalancedTransactions", "projectionMismatches"))
    report["ledger"] = {k: proof[k] for k in shown}

    ref_dsn = os.environ.get("REFERENCE_DATABASE_URL")
    if ref_dsn:
        ref = parse_target(ref_dsn)
        rconn = await connect(ref)
        try:
            ref_rev, ref_inventory = await revision(rconn), await schema_inventory(rconn)
        finally:
            await rconn.close()
        if ref_rev != rev:
            report["schemaDiff"] = f"reference is at {ref_rev}, target at {rev}: not compared"
        else:
            report["schemaDiff"] = {
                "missing": sorted(set(ref_inventory) - set(inventory)),
                "unexpected": sorted(set(inventory) - set(ref_inventory)),
            }
    print(json.dumps(report, indent=2, default=str))
    problems = (report["missingIndexes"] or report["reservedEmailNotHouse"]
                or report["rowsM0016WouldReject"]
                or not report["ledger"]["balanced"]
                or (isinstance(report.get("schemaDiff"), dict)
                    and any(report["schemaDiff"].values())))
    return 1 if problems else 0


# --------------------------------- backup -----------------------------------


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


async def cmd_backup() -> int:
    t = source_target()
    conn = await connect(t)
    try:
        server_major = conn.get_server_version().major
        pg_dump = pg_tool("pg_dump", server_major)
        BACKUPS.mkdir(mode=0o700, exist_ok=True)
        os.chmod(BACKUPS, 0o700)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dump = BACKUPS / f"meridian-{stamp}.dump"
        manifest_path = dump.with_suffix(".json")
        print(f"backing up {t.describe()} → {dump.relative_to(REPO)}")

        # One snapshot for the counts and the dump: the manifest describes
        # exactly what is in the file, even while the app keeps writing.
        async with conn.transaction(readonly=True, isolation="repeatable_read"):
            snapshot = await conn.fetchval("SELECT pg_export_snapshot()")
            rev = await revision(conn)
            counts = await row_counts(conn)
            inventory = await schema_inventory(conn)
            with LibpqEnv(t) as env:
                old_umask = os.umask(0o077)
                try:
                    proc = await asyncio.create_subprocess_exec(
                        pg_dump, "--format=custom", "--no-owner", "--no-privileges",
                        "--schema=public", f"--snapshot={snapshot}",
                        *[f"--exclude-table-data=public.{x}" for x in EXCLUDED_DATA],
                        f"--file={dump}", env=env)
                    code = await proc.wait()
                finally:
                    os.umask(old_umask)
            if code != 0:
                dump.unlink(missing_ok=True)
                raise SystemExit(f"pg_dump failed with exit code {code}")
    finally:
        await conn.close()

    manifest = {
        "createdAt": datetime.now(UTC).isoformat(),
        "source": t.describe(),
        "local": t.is_local,
        "serverMajor": server_major,
        "pgDumpMajor": tool_major(pg_dump),
        "revision": rev,
        "dump": dump.name,
        "bytes": dump.stat().st_size,
        "sha256": sha256(dump),
        "excludedData": EXCLUDED_DATA,
        "rowCounts": counts,
        "schemaInventorySha256": hashlib.sha256("\n".join(inventory).encode()).hexdigest(),
    }
    old_umask = os.umask(0o077)
    try:
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    finally:
        os.umask(old_umask)
    print(json.dumps({k: manifest[k] for k in ("revision", "bytes", "sha256")}, indent=2))
    print(f"manifest: {manifest_path.relative_to(REPO)}")
    print("The dump holds user emails and password hashes: keep it private, off any "
          "shared drive, and delete it when no longer needed.")
    return 0


# ---------------------------- restore verification --------------------------


async def cmd_verify_restore(dump_arg: str) -> int:
    dump = Path(dump_arg).resolve()
    manifest = json.loads(dump.with_suffix(".json").read_text())
    if sha256(dump) != manifest["sha256"]:
        raise SystemExit("checksum mismatch: the dump is not the file the manifest describes")

    dsn = os.environ.get("RESTORE_DATABASE_URL")
    if not dsn:
        raise SystemExit("Set RESTORE_DATABASE_URL to a LOCAL scratch database named "
                         "meridian_restore… (it is dropped and recreated).")
    target = parse_target(dsn)
    if not target.is_local or not target.database.startswith("meridian_restore"):
        raise SystemExit("RESTORE_DATABASE_URL must be a localhost database whose name "
                         "starts with meridian_restore.")

    admin = await connect(target, "postgres")
    try:
        major = admin.get_server_version().major
        if major != manifest["serverMajor"]:
            raise SystemExit(f"The backup is of PostgreSQL {manifest['serverMajor']} and the "
                             f"scratch server is {major}: use a server of the same version.")
        if manifest["pgDumpMajor"] != major:
            raise SystemExit(f"The backup was written by pg_dump {manifest['pgDumpMajor']}, which "
                             f"PostgreSQL {major} can't restore. Take a new one.")
        pg_restore = pg_tool("pg_restore", major)
        await admin.execute(f'DROP DATABASE IF EXISTS "{target.database}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{target.database}"')
    finally:
        await admin.close()

    with LibpqEnv(target) as env:
        proc = await asyncio.create_subprocess_exec(
            pg_restore, "--no-owner", "--no-privileges", "--exit-on-error",
            "--clean", "--if-exists", f"--dbname={target.database}", str(dump), env=env)
        if await proc.wait() != 0:
            raise SystemExit("pg_restore failed")

    conn = await connect(target)
    try:
        rev = await revision(conn)
        counts = await row_counts(conn)
        inventory = await schema_inventory(conn)
    finally:
        await conn.close()
    expected = {k: (0 if k in manifest["excludedData"] else v)
                for k, v in manifest["rowCounts"].items()}
    ledger = await ledger_proof(target)
    result = {
        "revisionMatches": rev == manifest["revision"],
        "rowCountsMatch": counts == expected,
        "countDiffs": {k: [expected.get(k), counts.get(k)]
                       for k in sorted(set(expected) | set(counts))
                       if expected.get(k) != counts.get(k)},
        "schemaMatches": hashlib.sha256("\n".join(inventory).encode()).hexdigest()
        == manifest["schemaInventorySha256"],
        "ledgerBalanced": ledger["balanced"],
        "tables": len(counts),
        "rows": sum(counts.values()),
    }
    print(json.dumps(result, indent=2))
    ok = all(result[k] for k in ("revisionMatches", "rowCountsMatch", "schemaMatches",
                                 "ledgerBalanced"))
    print("restore verified" if ok else "RESTORE VERIFICATION FAILED")
    if ok:
        manifest["restoreVerifiedAt"] = datetime.now(UTC).isoformat()
        manifest_path = dump.with_suffix(".json")
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    return 0 if ok else 1


# ---------------------------- backup inventory ------------------------------

# The free database plan promises no backups of its own: this is all there is.
BACKUP_MAX_AGE = timedelta(days=7)


async def cmd_backups() -> int:
    """Is there a recent backup of the live database that is intact and known
    to restore? Reads local files only. A dump of a database on this computer
    is listed but proves nothing about the live one."""
    now, usable = datetime.now(UTC), []
    for path in sorted(BACKUPS.glob("meridian-*.json"), reverse=True):
        m = json.loads(path.read_text())
        dump, age = path.with_suffix(".dump"), now - datetime.fromisoformat(m["createdAt"])
        state = ("MISSING" if not dump.exists()
                 else "DAMAGED" if sha256(dump) != m["sha256"]
                 else "restore verified" if m.get("restoreVerifiedAt") else "never restored")
        print(f"{dump.name}\t{age.days}d {age.seconds // 3600}h old\t{m['revision']}\t"
              f"{m['bytes'] / 1e6:.1f} MB\t{state}\t{m['source']}")
        if state == "restore verified" and m.get("local") is False:
            usable.append(age)
    if usable and min(usable) <= BACKUP_MAX_AGE:
        print("ok: a recent backup of a remote database is known to restore")
        return 0
    print(f"NOT COVERED: no backup from the last {BACKUP_MAX_AGE.days} days "
          "of a remote database is known to restore. "
          "Run backup, then verify-restore.")
    return 1


# ------------------------------ live profiles -------------------------------


async def cmd_profiles(base_url: str) -> int:
    """Every leaderboard trader's public profile resolves (read-only HTTP)."""
    import httpx

    base = base_url.rstrip("/")
    if urlsplit(base).scheme not in ("http", "https"):
        raise SystemExit("Pass the site origin, e.g. https://<app>.onrender.com")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        board = (await client.get(f"{base}/api/leaderboard", params={"limit": 100})).json()
        entries = board["leaderboard"]
        by_id = by_name = failed = 0
        for e in entries:
            r = await client.get(f"{base}/api/users/id/{e['id']}")
            if r.status_code == 200 and r.json()["user"]["displayName"] == e["trader"]:
                by_id += 1
                continue
            r = await client.get(f"{base}/api/users/{quote(e['trader'], safe='')}")
            if r.status_code == 200:
                by_name += 1
            else:
                failed += 1
    print(json.dumps({"traders": len(entries), "resolvedById": by_id,
                      "resolvedByNameOnly": by_name, "failed": failed}, indent=2))
    return 1 if failed or not entries else 0


def main() -> None:
    args = sys.argv[1:]
    if args and re.match(r"^postgres(ql)?(\+\w+)?://", args[-1]):
        sys.exit("Do not pass the database URI as an argument; set DATABASE_URL instead.")
    commands = {
        ("check",): cmd_check,
        ("backup",): cmd_backup,
        ("backups",): cmd_backups,
    }
    if tuple(args) in commands:
        sys.exit(asyncio.run(commands[tuple(args)]()))
    if len(args) == 2 and args[0] == "verify-restore":
        sys.exit(asyncio.run(cmd_verify_restore(args[1])))
    if len(args) == 2 and args[0] == "profiles":
        sys.exit(asyncio.run(cmd_profiles(args[1])))
    sys.exit(__doc__)


if __name__ == "__main__":
    main()

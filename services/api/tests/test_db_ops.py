"""scripts/db-ops.py against a real server: a backup that was never restored
is a guess, and so is a restore command nobody ran."""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from app.db import engine
from tests.conftest import TEST_DSN
from tests.test_market_cancel import _create_market, _scalar

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "db-ops.py"
SERVER = TEST_DSN.replace("+asyncpg", "").rsplit("/", 1)[0]


@pytest.fixture
def ops(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("db_ops", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "db_ops", module)
    spec.loader.exec_module(module)
    rules = module.state_rules()
    monkeypatch.setattr(module, "state_rules", lambda: rules)
    monkeypatch.setattr(module, "REPO", tmp_path)
    monkeypatch.setattr(module, "BACKUPS", tmp_path / "backups")
    monkeypatch.setenv("RESTORE_DATABASE_URL", f"{SERVER}/meridian_restore_test")
    return module


def _fake_tool(folder: Path, name: str, version: int) -> None:
    path = folder / name
    path.write_text(f"#!/bin/sh\necho '{name} (PostgreSQL) {version}.1'\n")
    path.chmod(0o755)


async def test_a_backup_restores(client, alice, user_client, ops, capsys):
    major = int(await _scalar("SHOW server_version_num")) // 10_000
    try:
        ops.pg_tool("pg_dump", major)
    except SystemExit as err:
        if os.environ.get("REQUIRE_PG_TOOLS"):
            raise
        pytest.skip(str(err))
    slug = (await _create_market())["slug"]
    ca = await user_client("alice@test.io")
    await ca.post(f"/api/markets/{slug}/orders",
                  json={"side": "yes", "action": "buy", "dollarsCents": 1000})
    assert await ops.cmd_backup() == 0
    [dump] = ops.BACKUPS.glob("*.dump")
    try:
        assert await ops.cmd_verify_restore(str(dump)) == 0, capsys.readouterr().out
    finally:
        async with engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text("DROP DATABASE IF EXISTS meridian_restore_test WITH (FORCE)"))
    assert "restoreVerifiedAt" in json.loads(dump.with_suffix(".json").read_text())
    assert dump.stat().st_mode & 0o077 == 0


async def test_tools_of_another_version_are_refused_before_anything_is_written(
        client, ops, monkeypatch, tmp_path):
    for name in ("pg_dump", "pg_restore"):
        _fake_tool(tmp_path, name, 99)
    monkeypatch.setenv("PG_BIN", str(tmp_path))
    with pytest.raises(SystemExit, match="needs pg_dump"):
        await ops.cmd_backup()
    assert not ops.BACKUPS.exists()


async def test_check_names_the_rows_a_migration_would_stop_at(client, alice, ops):
    async def rejected():
        async with engine.connect() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            return (await ops.data_checks(raw, "m0009"))["rowsM0016WouldReject"]

    assert await rejected() == {}
    slug = (await _create_market())["slug"]
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE markets DROP CONSTRAINT markets_outcome_check"))
        await conn.execute(text("UPDATE markets SET status = 'resolved' WHERE slug = :s"),
                           {"s": slug})
    try:
        assert await rejected() == {"markets_outcome_check": 1}
    finally:
        rule = next(r for _, name, r in ops.state_rules() if name == "markets_outcome_check")
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE markets SET status = 'open' WHERE slug = :s"),
                               {"s": slug})
            await conn.execute(text(
                f"ALTER TABLE markets ADD CONSTRAINT markets_outcome_check CHECK ({rule})"))

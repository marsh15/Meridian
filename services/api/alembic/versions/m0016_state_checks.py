"""Database checks for the states the app relies on but never declared.

Until now a bug or a hand-typed UPDATE could store a market with an unknown
status, a resolved market without an outcome, or negative cash or shares,
and every reader would trust it. These make such a write fail instead.

Each check is added without reading the table (new writes obey it at once),
committed, then validated against the stored rows while trading goes on. If
a row already breaks a rule the migration stops and names the constraint:
fix that row and run it again. The previous release runs unchanged against
this schema.
"""

from alembic import op

revision = "m0016"
down_revision = "m0015"

CHECKS = (
    ("markets", "markets_status_check",
     "status IN ('open', 'closed', 'resolved', 'cancelled')"),
    # spelled with IS NULL throughout: a CHECK that evaluates to NULL passes
    ("markets", "markets_outcome_check",
     "(status = 'resolved') = (outcome IS NOT NULL) "
     "AND (outcome IS NULL OR outcome IN ('yes', 'no'))"),
    ("users", "users_balance_check", "balance_cents >= 0"),
    ("positions", "positions_amounts_check", "shares >= 0 AND cost_cents >= 0"),
)


def upgrade() -> None:
    # one short transaction per statement, so no lock is held across a scan
    with op.get_context().autocommit_block():
        for table, name, rule in CHECKS:
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}, "
                       f"ADD CONSTRAINT {name} CHECK ({rule}) NOT VALID")
        for table, name, _ in CHECKS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    for table, name, _ in CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")

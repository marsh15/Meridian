"""Indexes for the retention purges (app/retention.py, outbox_cleanup.py).

Index-only and additive: no data changes, and code from before this
revision runs unchanged against it. The tables involved are small on the
free-tier deployment, so plain CREATE INDEX (brief write lock) is used;
switch to CONCURRENTLY outside a transaction if they ever grow large.
"""

from alembic import op

revision = "m0012"
down_revision = "m0011"

INDEXES = (
    ("ix_idempotency_keys_created_at", "idempotency_keys (created_at)"),
    ("ix_intel_artifacts_created_at", "intel_artifacts (created_at)"),
    ("ix_outbox_events_published_at",
     "outbox_events (published_at) WHERE published_at IS NOT NULL"),
)


def upgrade() -> None:
    for name, target in INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")


def downgrade() -> None:
    for name, _ in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")

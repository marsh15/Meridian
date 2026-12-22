"""intel_usage: one row per model call, the ledger behind the AI limits.

In-process counters reset whenever the API restarts, which on Render's free
plan is every time it wakes. A limit that exists to bound spending has to
survive that, so it is counted here. Additive: the previous release ignores
the table.
"""

from alembic import op

revision = "m0014"
down_revision = "m0013"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS intel_usage (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            kind TEXT NOT NULL CHECK (kind IN ('brief', 'explain')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_intel_usage_created_at ON intel_usage (created_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_intel_usage_user "
               "ON intel_usage (user_id, created_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS intel_usage")

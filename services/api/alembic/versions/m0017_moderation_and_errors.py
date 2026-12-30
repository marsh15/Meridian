"""Reports from readers, hidden markets, and a log of unhandled errors.

A hidden market leaves every public page. The check makes that safe: only a
market that has already paid out or refunded can be hidden, so nobody's
shares disappear with it. app_errors keeps no request data, only which route
failed and with what kind of exception. Additive: the previous release
ignores all of it.
"""

from alembic import op

revision = "m0017"
down_revision = "m0016"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE markets ADD COLUMN IF NOT EXISTS hidden_at TIMESTAMPTZ,
          DROP CONSTRAINT IF EXISTS markets_hidden_check,
          ADD CONSTRAINT markets_hidden_check
            CHECK (hidden_at IS NULL OR status IN ('resolved', 'cancelled'))
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS market_reports (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            market_id INTEGER NOT NULL REFERENCES markets(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            reason TEXT NOT NULL
              CHECK (reason IN ('offensive', 'personal', 'unclear', 'spam', 'other')),
            details TEXT NOT NULL DEFAULT '' CHECK (length(details) <= 500),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            closed_at TIMESTAMPTZ,
            UNIQUE (market_id, user_id)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_market_reports_open "
               "ON market_reports (market_id) WHERE closed_at IS NULL")
    op.execute("""
        CREATE TABLE IF NOT EXISTS app_errors (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            route TEXT NOT NULL,
            error TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_app_errors_created_at ON app_errors (created_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS app_errors")
    op.execute("DROP TABLE IF EXISTS market_reports")
    op.execute("ALTER TABLE markets DROP COLUMN IF EXISTS hidden_at")

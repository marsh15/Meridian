"""Display names unique case-insensitively.

Existing duplicates are renamed first (later account keeps its name plus a
numeric suffix: "Sam" -> "Sam 2"), skipping any suffix already taken, so the
unique index can never fail on live data.
"""

from alembic import op

revision = "m0010"
down_revision = "m0009"


def upgrade() -> None:
    op.execute("""
        DO $$
        DECLARE
            r RECORD;
            n INT;
            candidate TEXT;
        BEGIN
            FOR r IN
                SELECT id, display_name FROM (
                    SELECT id, display_name,
                           row_number() OVER (PARTITION BY lower(display_name)
                                              ORDER BY id) AS rn
                    FROM users
                ) d WHERE rn > 1 ORDER BY id
            LOOP
                n := 2;
                LOOP
                    candidate := left(r.display_name, 40 - length(n::text) - 1) || ' ' || n;
                    EXIT WHEN NOT EXISTS (
                        SELECT 1 FROM users WHERE lower(display_name) = lower(candidate)
                    );
                    n := n + 1;
                END LOOP;
                UPDATE users SET display_name = candidate WHERE id = r.id;
            END LOOP;
        END $$;
    """)
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_display_name_lower "
        "ON users (lower(display_name))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_users_display_name_lower")

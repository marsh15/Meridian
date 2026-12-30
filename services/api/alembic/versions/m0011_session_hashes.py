"""Keep existing cookies valid while retiring plaintext session storage."""

from alembic import op

revision = "m0011"
down_revision = "m0010"


def upgrade() -> None:
    op.alter_column("sessions", "token", new_column_name="token_hash")
    op.execute(
        "UPDATE sessions SET token_hash = encode(sha256(convert_to(token_hash, 'UTF8')), 'hex')"
    )
    op.create_index("ix_sessions_expires_at", "sessions", ["expires_at"])


def downgrade() -> None:
    # A digest cannot be converted back to a bearer token.
    op.execute("DELETE FROM sessions")
    op.drop_index("ix_sessions_expires_at", table_name="sessions")
    op.alter_column("sessions", "token_hash", new_column_name="token")

"""Store idempotent responses as exact text.

JSONB normalizes key order, so a replay rendered from it was semantically equal to the
original response but not byte-identical. Replays must be indistinguishable from the
original, so keep the serialized body verbatim.

Revision ID: 0002
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE idempotency_keys "
        "ALTER COLUMN response_body TYPE TEXT USING response_body::text"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE idempotency_keys "
        "ALTER COLUMN response_body TYPE JSONB USING response_body::jsonb"
    )

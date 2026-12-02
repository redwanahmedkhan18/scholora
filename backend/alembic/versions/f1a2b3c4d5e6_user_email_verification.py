"""verified email change - pending proposal + verification timestamp (Campaign 40)

Email is a login identifier. This adds the columns a safe, verified change needs without touching any
existing value: every current account keeps its exact email and starts as ``email_verified_at = NULL``
(truthfully "not verified through the new flow" - we do **not** invent a verification timestamp). The
``pending_*`` columns hold an unconfirmed proposal until the new mailbox proves ownership; the token is
stored only as a hash.

Revision ID: f1a2b3c4d5e6
Revises: e7f8a9b0c1d2
"""
import sqlalchemy as sa
from alembic import op

revision = "f1a2b3c4d5e6"
down_revision = "e7f8a9b0c1d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(), nullable=True))
    op.add_column("users", sa.Column("pending_email", sa.String(200), nullable=True))
    op.add_column("users", sa.Column("pending_email_token_hash", sa.String(128), nullable=True))
    op.add_column("users", sa.Column("pending_email_expires_at", sa.DateTime(), nullable=True))
    op.add_column("users", sa.Column("pending_email_requested_at", sa.DateTime(), nullable=True))
    op.add_column("users", sa.Column("pending_email_requested_by", sa.String(200), nullable=True))


def downgrade() -> None:
    for column in ("pending_email_requested_by", "pending_email_requested_at",
                   "pending_email_expires_at", "pending_email_token_hash", "pending_email",
                   "email_verified_at"):
        op.drop_column("users", column)

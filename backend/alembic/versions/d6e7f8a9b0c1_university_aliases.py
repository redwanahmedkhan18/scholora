"""university aliases - former names, abbreviations and renames (Campaign 24)

An institution that changes its name must not become two institutions, and a student typing the
former name must still reach the record. One table, one unique constraint on the normalised name.

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
"""
import sqlalchemy as sa
from alembic import op

revision = "d6e7f8a9b0c1"
down_revision = "c5d6e7f8a9b0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "university_aliases",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("university_id", sa.Integer(),
                  sa.ForeignKey("universities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("name_normalized", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False, server_default="ALIAS"),
        sa.Column("source_url", sa.String(600), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_university_aliases_university_id", "university_aliases", ["university_id"])
    op.create_index("ix_university_aliases_name_normalized", "university_aliases",
                    ["name_normalized"], unique=True)


def downgrade() -> None:
    op.drop_table("university_aliases")

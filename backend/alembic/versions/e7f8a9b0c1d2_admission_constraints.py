"""admission constraints - nationality-scoped admission rules (Campaign 27)

One table, one claim link. A constraint is student-facing only when its backing
`DataVerification` row is VERIFIED, so the review workflow, the reviewer gate and the audit trail
apply unchanged.

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
"""
import sqlalchemy as sa
from alembic import op

revision = "e7f8a9b0c1d2"
down_revision = "d6e7f8a9b0c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admission_constraints",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("verification_id", sa.Integer(),
                  sa.ForeignKey("data_verifications.id", ondelete="SET NULL"), nullable=True),
        sa.Column("entity_type", sa.String(40), nullable=False, server_default="university"),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("nationality_iso2", sa.String(2), nullable=True),
        sa.Column("constraint_kind", sa.String(40), nullable=False),
        sa.Column("admissions_level", sa.String(20), nullable=True),
        sa.Column("value_int", sa.Integer(), nullable=True),
        sa.Column("value_text", sa.String(200), nullable=True),
        sa.Column("official_label", sa.String(300), nullable=False),
        sa.Column("evidence_excerpt", sa.Text(), nullable=True),
        sa.Column("source_url", sa.String(600), nullable=True),
        sa.Column("source_type", sa.String(60), nullable=True),
        sa.Column("retrieved_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_admission_constraints_verification_id", "admission_constraints",
                    ["verification_id"])
    op.create_index("ix_admission_constraints_entity", "admission_constraints",
                    ["entity_type", "entity_id"])
    op.create_index("ix_admission_constraints_nationality", "admission_constraints",
                    ["nationality_iso2"])
    op.create_index("ix_admission_constraints_kind", "admission_constraints", ["constraint_kind"])


def downgrade() -> None:
    op.drop_index("ix_admission_constraints_kind", table_name="admission_constraints")
    op.drop_index("ix_admission_constraints_nationality", table_name="admission_constraints")
    op.drop_index("ix_admission_constraints_entity", table_name="admission_constraints")
    op.drop_index("ix_admission_constraints_verification_id", table_name="admission_constraints")
    op.drop_table("admission_constraints")

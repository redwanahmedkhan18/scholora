"""Persisted eligibility assessments + the two applicant facts they need (Campaign 75)

An eligibility verdict is only trustworthy if it can be re-run and compared. Two tables make that
possible: the assessment (verdict, evidence fingerprint, evaluator version, the applicant answers
it used) and one row per assessed dimension, so "which requirement was unknown" is queryable rather
than buried in a JSON blob.

Nothing here duplicates an institutional claim: the requirement values are read live through the
read-time verification policy, and a change to them changes the fingerprint, which makes the stored
verdict fail closed instead of ageing into a lie.

Two columns are added to ``student_profiles`` because the engine cannot assess a Bangladeshi
qualification without them and must not guess instead:

* ``qualification_duration_years`` — a three-year and a four-year bachelor's are not interchangeable,
  and the profile could not previously express which one the student holds.
* ``awarding_country`` — decides whether a Bangladesh-specific equivalency rule applies at all.
  NULL means "not stated", never "Bangladesh by default".

Both are nullable, so every existing row keeps its meaning.

Revision ID: c3d4e5f6a7b8
Revises: a1b2c3d4e5f7

Production implications: two new tables and two nullable columns; no existing column is altered,
backfilled or dropped, and no catalogue/claims row is touched. Downgrade is complete and lossless
for every pre-existing table.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c3d4e5f6a7b8"
down_revision = "a1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("student_profiles",
                  sa.Column("qualification_duration_years", sa.Float(), nullable=True))
    op.add_column("student_profiles", sa.Column("awarding_country", sa.String(80), nullable=True))

    op.create_table(
        "eligibility_assessments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_token", sa.String(64), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("student_profile_id", sa.Integer(),
                  sa.ForeignKey("student_profiles.id"), nullable=True),
        sa.Column("program_id", sa.Integer(), sa.ForeignKey("programs.id"), nullable=False),
        sa.Column("university_id", sa.Integer(), sa.ForeignKey("universities.id"), nullable=True),
        sa.Column("verdict", sa.String(32), nullable=False),
        sa.Column("evidence_fingerprint", sa.String(64), nullable=False),
        sa.Column("evaluator_version", sa.String(40), nullable=False),
        sa.Column("policy_version", sa.String(40), nullable=False),
        sa.Column("computed_at", sa.DateTime(), nullable=False),
        # JSONB on PostgreSQL, plain JSON elsewhere - the same variant the models declare. Plain
        # ``sa.JSON`` would create ``json`` on PostgreSQL, which has no equality operator and breaks
        # SELECT DISTINCT over the table.
        sa.Column("result", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
        sa.Column("applicant_snapshot", sa.JSON().with_variant(JSONB(), "postgresql"),
                  nullable=True),
        sa.Column("missing_information", sa.JSON().with_variant(JSONB(), "postgresql"),
                  nullable=True),
        sa.Column("conflicts", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True),
        sa.Column("superseded_by_id", sa.Integer(),
                  sa.ForeignKey("eligibility_assessments.id"), nullable=True),
        sa.Column("is_superseded", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_eligibility_assessments_public_token", "eligibility_assessments",
                    ["public_token"], unique=True)
    for column in ("user_id", "student_profile_id", "program_id", "university_id", "verdict",
                   "evidence_fingerprint", "computed_at", "superseded_by_id", "is_superseded"):
        op.create_index(f"ix_eligibility_assessments_{column}", "eligibility_assessments", [column])

    op.create_table(
        "eligibility_assessment_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("assessment_id", sa.Integer(),
                  sa.ForeignKey("eligibility_assessments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("dimension_key", sa.String(60), nullable=False),
        sa.Column("label", sa.String(160), nullable=False),
        sa.Column("scope", sa.String(40), nullable=False),
        sa.Column("mandatory", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("evidence_status", sa.String(32), nullable=False),
        sa.Column("applicant_status", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("requirement_value", sa.Text(), nullable=True),
        sa.Column("source_url", sa.String(600), nullable=True),
        sa.Column("verified_at", sa.DateTime(), nullable=True),
        sa.Column("evidence_excerpt", sa.Text(), nullable=True),
    )
    op.create_index("ix_eligibility_assessment_items_assessment_id",
                    "eligibility_assessment_items", ["assessment_id"])
    op.create_index("ix_eligibility_assessment_items_dimension_key",
                    "eligibility_assessment_items", ["dimension_key"])


def downgrade() -> None:
    op.drop_index("ix_eligibility_assessment_items_dimension_key",
                  table_name="eligibility_assessment_items")
    op.drop_index("ix_eligibility_assessment_items_assessment_id",
                  table_name="eligibility_assessment_items")
    op.drop_table("eligibility_assessment_items")
    for column in ("is_superseded", "superseded_by_id", "computed_at", "evidence_fingerprint",
                   "verdict", "university_id", "program_id", "student_profile_id", "user_id",
                   "public_token"):
        op.drop_index(f"ix_eligibility_assessments_{column}", table_name="eligibility_assessments")
    op.drop_table("eligibility_assessments")
    op.drop_column("student_profiles", "awarding_country")
    op.drop_column("student_profiles", "qualification_duration_years")

"""admissions cycle metadata, source snapshots and monitor jobs

Campaign 23. Three new tables, no change to existing ones, so every current API consumer keeps
working and no existing admissions claim is touched. Cycle metadata is deliberately separate from
``data_verifications``: a source's verification status and a cycle's lifecycle are different facts,
and a cycle is not "verified" because a page was verified.

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
"""
import sqlalchemy as sa
from alembic import op

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admission_cycles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("verification_id", sa.Integer(),
                  sa.ForeignKey("data_verifications.id", ondelete="SET NULL"), nullable=True),
        sa.Column("entity_type", sa.String(40), nullable=False, server_default="university"),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("field_name", sa.String(60), nullable=False),
        sa.Column("official_label", sa.String(160), nullable=False),
        sa.Column("normalized", sa.String(60), nullable=True),
        sa.Column("cycle_format", sa.String(40), nullable=True),
        sa.Column("start_year", sa.Integer(), nullable=True),
        sa.Column("end_year", sa.Integer(), nullable=True),
        sa.Column("intake", sa.String(40), nullable=True),
        sa.Column("round_label", sa.String(40), nullable=True),
        sa.Column("lifecycle", sa.String(20), nullable=False, server_default="UNDETERMINED"),
        sa.Column("application_opens", sa.Date(), nullable=True),
        sa.Column("application_closes", sa.Date(), nullable=True),
        sa.Column("cycle_starts", sa.Date(), nullable=True),
        sa.Column("cycle_ends", sa.Date(), nullable=True),
        sa.Column("published_on", sa.Date(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="CANDIDATE"),
        sa.Column("change_kind", sa.String(20), nullable=False, server_default="NEW"),
        sa.Column("evidence_excerpt", sa.Text(), nullable=True),
        sa.Column("source_url", sa.String(500), nullable=True),
        sa.Column("superseded_by_id", sa.Integer(),
                  sa.ForeignKey("admission_cycles.id", ondelete="SET NULL"), nullable=True),
        sa.Column("retrieved_at", sa.DateTime(), nullable=True),
        sa.Column("reviewed_by", sa.String(160), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("review_note", sa.String(400), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    for column in ("verification_id", "entity_type", "entity_id", "field_name", "normalized",
                   "start_year", "lifecycle", "status", "change_kind"):
        op.create_index(f"ix_admission_cycles_{column}", "admission_cycles", [column])

    op.create_table(
        "source_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_url", sa.String(500), nullable=False, unique=True),
        sa.Column("entity_type", sa.String(40), nullable=True),
        sa.Column("entity_id", sa.Integer(), nullable=True),
        sa.Column("etag", sa.String(200), nullable=True),
        sa.Column("last_modified", sa.String(80), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=True),
        sa.Column("text_hash", sa.String(64), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("byte_size", sa.Integer(), nullable=True),
        sa.Column("changed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("fetched_at", sa.DateTime(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=True),
        sa.Column("document_key", sa.String(80), nullable=True),
        sa.Column("revalidation_requested_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_source_snapshots_entity_id", "source_snapshots", ["entity_id"])
    op.create_index("ix_source_snapshots_content_hash", "source_snapshots", ["content_hash"])
    op.create_index("ix_source_snapshots_document_key", "source_snapshots", ["document_key"])

    op.create_table(
        "monitor_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="QUEUED"),
        sa.Column("cursor_url", sa.String(500), nullable=True),
        sa.Column("sources_checked", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("changes_found", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("candidates_created", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_monitor_jobs_status", "monitor_jobs", ["status"])
    op.create_index("ix_monitor_jobs_lease_until", "monitor_jobs", ["lease_until"])


def downgrade() -> None:
    op.drop_table("monitor_jobs")
    op.drop_table("source_snapshots")
    op.drop_table("admission_cycles")

"""Record executions of the external operations scheduler (Campaign 77)

Render's Free tier sleeps, so the schedule cannot depend on an in-process thread. An outside caller
(Google Apps Script) drives the maintenance jobs over an authenticated endpoint; `automation_runs`
is where each of those requests is recorded so a failure is visible and an execution is auditable.
`execution_id` is unique, which makes a retried delivery idempotent and gives replay protection a
second line of defence behind the HMAC timestamp check.

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b5c6d7e8f9a0"
down_revision = "a4b5c6d7e8f9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "automation_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("execution_id", sa.String(length=120), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False, server_default="GOOGLE_APPS_SCRIPT"),
        sa.Column("tasks", sa.String(length=400), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="OK"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_category", sa.String(length=40), nullable=True),
        sa.Column("diagnostic", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("execution_id", name="uq_automation_runs_execution_id"),
    )
    op.create_index("ix_automation_runs_execution_id", "automation_runs", ["execution_id"], unique=True)
    op.create_index("ix_automation_runs_status", "automation_runs", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_automation_runs_status", table_name="automation_runs")
    op.drop_index("ix_automation_runs_execution_id", table_name="automation_runs")
    op.drop_table("automation_runs")

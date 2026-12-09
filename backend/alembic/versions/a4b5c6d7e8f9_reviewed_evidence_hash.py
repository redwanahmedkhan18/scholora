"""Bind an evidence approval to the passage that was read (Campaign 77)

A reviewer approves a *sentence*, not a URL. Before this column, a claim approved against one
paragraph kept that approval for ever: a later capture could record entirely different wording on the
same page and the value went on being presented as current, with a named reviewer's stamp on prose
they never saw.

``reviewed_evidence_hash`` records the ``evidence_text_hash`` in force at the moment of approval.
``app.core.verification_policy`` compares it with the claim's current capture and reports
``PASSAGE_CHANGED`` when they differ, so the value stops being presented as current until a person
reads the new words and decides again.

Nullable by design: NULL means "the approval predates this binding, or the claim carried no captured
passage". It never means "any wording is acceptable".

Revision ID: a4b5c6d7e8f9
Revises: c3d4e5f6a7b8
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a4b5c6d7e8f9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("data_verifications") as batch:
        batch.add_column(sa.Column("reviewed_evidence_hash", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("data_verifications") as batch:
        batch.drop_column("reviewed_evidence_hash")

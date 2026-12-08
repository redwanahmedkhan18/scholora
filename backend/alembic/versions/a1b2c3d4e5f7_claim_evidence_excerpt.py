"""Excerpt columns on a claim (Campaign 68)

The first evidence preparation recorded the source URL and a fingerprint of the whole page, but the
"excerpt" it stored was ``text[:600]`` - the page head, which on a real institutional site is a
masthead, a cookie banner and a menu. A reviewer was therefore handed navigation as evidence, and
0 of 73 prepared facts had their supporting sentence inside the excerpt.

These five columns let a claim carry the sentence that actually states its value, where on the page
it was found, how that attempt went, the fingerprint of the prose it came from, and when it was
taken. All are nullable: an existing claim keeps every value it had and simply has "no excerpt
captured yet", which is the truth about it. Nothing is backfilled with invented text.

Revision ID: a1b2c3d4e5f7
Revises: f1a2b3c4d5e6
"""
import sqlalchemy as sa
from alembic import op

revision = "a1b2c3d4e5f7"
down_revision = "f1a2b3c4d5e6"
branch_labels = None
depends_on = None

COLUMNS = (
    ("evidence_excerpt", sa.Text()),
    ("evidence_location", sa.String(300)),
    ("evidence_status", sa.String(40)),
    ("evidence_text_hash", sa.String(64)),
    ("evidence_scope", sa.String(80)),
    ("evidence_captured_at", sa.DateTime()),
)


def upgrade() -> None:
    for name, kind in COLUMNS:
        op.add_column("data_verifications", sa.Column(name, kind, nullable=True))
    # The reviewer queue asks for "claims with no excerpt" and for the failures by name.
    op.create_index("ix_data_verifications_evidence_status", "data_verifications",
                    ["evidence_status"])


def downgrade() -> None:
    op.drop_index("ix_data_verifications_evidence_status", table_name="data_verifications")
    for name, _ in reversed(COLUMNS):
        op.drop_column("data_verifications", name)

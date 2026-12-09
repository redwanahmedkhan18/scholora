"""Admissions-cycle metadata, source snapshots and durable monitoring jobs (Campaign 23).

Three separate concepts, deliberately not merged:

* **Source verification status** — is this claim backed by an official source? (existing
  ``data_verifications.status``).
* **Cycle lifecycle** — where does this *cycle* sit in time: UPCOMING / OPEN / CLOSED / HISTORICAL /
  UNDETERMINED, derived only from explicit dates or explicit wording.
* **Application window** — ``application_opens`` / ``application_closes``, filled only when an official
  source states them. An academic-year label never implies an open window.

Cycle metadata hangs off the admissions source it describes (a ``data_verifications`` row), not off the
university, so one institution can hold a 2026–2027 undergraduate guide, a 2027 master's guide and an
undated doctoral page at the same time without any of them overwriting another.

Nothing here encodes a year. Labels are free text; years are parsed from whatever the institution
published, from 1999 to 2099 and beyond.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin

# Lifecycle vocabulary for a *cycle*. Extensible strings, not a database enum: a new state must never
# require a migration, and the same is true of adding a new academic calendar.
CYCLE_UPCOMING = "UPCOMING"
CYCLE_OPEN = "OPEN"
CYCLE_CLOSED = "CLOSED"
#: Recruitment stopped by the institution's own statement ("Recruitment is currently paused"). Only a
#: reviewer can record it: no date arithmetic produces a pause, and a closed deadline is not one.
#: Campaign 77 added it because Campaign 76 captured exactly such a sentence and the vocabulary
#: could not hold it without calling a paused route "closed" or "not eligible".
CYCLE_PAUSED = "PAUSED"
CYCLE_HISTORICAL = "HISTORICAL"
CYCLE_UNDETERMINED = "UNDETERMINED"

# Metadata status is separate from source verification: a CANDIDATE cycle row is a machine finding
# awaiting review and must never be presented as verified guidance.
META_VERIFIED = "VERIFIED"
META_CANDIDATE = "CANDIDATE"
META_REJECTED = "REJECTED"


class AdmissionCycle(Base, TimestampMixin):
    """The admissions cycle an individual source describes."""

    __tablename__ = "admission_cycles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The admissions claim this cycle describes. A shared master's/doctoral guide is one claim and
    # therefore one cycle row, not two.
    verification_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("data_verifications.id", ondelete="SET NULL"), nullable=True, index=True)
    entity_type: Mapped[str] = mapped_column(String(40), default="university", index=True)
    entity_id: Mapped[int] = mapped_column(Integer, index=True)
    field_name: Mapped[str] = mapped_column(String(60), index=True)  # admissions_page_graduate, ...

    # Official wording is preserved verbatim; the normalized form is derived and optional.
    official_label: Mapped[str] = mapped_column(String(160))
    normalized: Mapped[Optional[str]] = mapped_column(String(60), nullable=True, index=True)
    cycle_format: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    start_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    end_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    intake: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    round_label: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)

    lifecycle: Mapped[str] = mapped_column(String(20), default=CYCLE_UNDETERMINED, index=True)
    application_opens: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    application_closes: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    cycle_starts: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    cycle_ends: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    published_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    status: Mapped[str] = mapped_column(String(20), default=META_CANDIDATE, index=True)
    #: Why this row exists: NEW (a cycle first seen), CHANGED (the same cycle's dates or wording
    #: moved), REVALIDATION (a verified source's content changed after verification), CONFLICT
    #: (the source states more than one cycle and no reading may be chosen automatically) or
    #: DISCOVERED (a linked official guide that was not known before).
    change_kind: Mapped[str] = mapped_column(String(20), default="NEW", index=True)
    evidence_excerpt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    superseded_by_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("admission_cycles.id", ondelete="SET NULL"), nullable=True)
    #: When the page/document this row was read from was last retrieved.
    retrieved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    #: A reviewer's reason, kept verbatim. Never written by the monitor.
    review_note: Mapped[Optional[str]] = mapped_column(String(400), nullable=True)


class SourceSnapshot(Base, TimestampMixin):
    """What a monitored official source looked like the last time it was fetched."""

    __tablename__ = "source_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_url: Mapped[str] = mapped_column(String(500), unique=True, index=True)
    entity_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    entity_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    etag: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    last_modified: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    #: Fingerprint of the *meaningful* text. Official pages carry rotating timestamps, nonces and
    #: "last updated" stamps, so a raw byte hash reports a change on almost every fetch. Meaningful
    #: changes (a deadline, a cycle label) still differ here.
    text_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    byte_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    changed: Mapped[bool] = mapped_column(Boolean, default=False)
    fetched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    #: A stable identity for the *document*, independent of where it is hosted: the same PDF
    #: republished under a new filename is recognised as the same document, not a new cycle.
    document_key: Mapped[Optional[str]] = mapped_column(String(80), nullable=True, index=True)
    #: Set when the content of an already-verified source changed. It is a request for a human
    #: to look again - never a change of the claim's verification status.
    revalidation_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)


class MonitorJob(Base, TimestampMixin):
    """Durable job state, so monitoring survives a free-tier instance sleeping mid-run."""

    __tablename__ = "monitor_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(20), default="QUEUED", index=True)  # QUEUED/RUNNING/DONE/FAILED
    cursor_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    sources_checked: Mapped[int] = mapped_column(Integer, default=0)
    changes_found: Mapped[int] = mapped_column(Integer, default=0)
    candidates_created: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Lease prevents two workers running the same job; an expired lease makes the job resumable.
    lease_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)

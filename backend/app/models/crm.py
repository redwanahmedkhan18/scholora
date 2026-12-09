"""People, pipeline and governance: users, students, leads, applications, documents,
brochures, WhatsApp conversations, analytics, verification and audit."""
from datetime import date, datetime
from typing import List, Optional

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.core.database import Base
from app.models.base import JSONType, TimestampMixin


class User(Base, TimestampMixin):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(40), default="STUDENT")
    # ADMIN / SENIOR_COUNSELOR / COUNSELOR / DATA_MANAGER / APPLICATION_OFFICER / STUDENT (§91)
    phone: Mapped[Optional[str]] = mapped_column(String(40))
    avatar_url: Mapped[Optional[str]] = mapped_column(String(600))
    is_active: Mapped[bool] = mapped_column(default=True)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # --- multi-factor authentication (§91) -------------------------------
    # NB: there is deliberately no `mfa_enabled` flag. Enrolment state is derived from
    # mfa_secret + mfa_confirmed_at; a separate boolean drifted out of sync and made
    # the seeded admin look protected when it had no secret at all.
    mfa_secret: Mapped[Optional[str]] = mapped_column(String(64))
    mfa_confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    mfa_recovery_codes: Mapped[Optional[list]] = mapped_column(JSONType, default=list)
    # The TOTP time-step of the last accepted code. A code belongs to a 30-second step and
    # was previously accepted for the whole drift window, so a captured code could be
    # replayed for up to 90 seconds. Anything at or below this step is now refused.
    mfa_last_used_step: Mapped[Optional[int]] = mapped_column(Integer)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # --- email identity + verified email change (Campaign 40) ----------------
    # Email is the login identifier, so replacing it is an identity change, not data entry.
    # The canonical `email` is only ever replaced after the *new* address proves ownership by
    # receiving a single-use token. Until then the proposal lives in `pending_email` and the
    # current address stays authoritative. None of these columns is writable through the generic
    # admin CRUD; the only writer is app/services/identity.py.
    email_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    pending_email: Mapped[Optional[str]] = mapped_column(String(200))
    # The token is stored as a hash, never in plaintext: a database or backup reader cannot use it.
    pending_email_token_hash: Mapped[Optional[str]] = mapped_column(String(128))
    pending_email_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    pending_email_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    pending_email_requested_by: Mapped[Optional[str]] = mapped_column(String(200))


class StudentProfile(Base, TimestampMixin):
    """§32 - the profile that feeds the eligibility and matching engines."""
    __tablename__ = "student_profiles"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    public_token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160))
    email: Mapped[Optional[str]] = mapped_column(String(200))
    phone: Mapped[Optional[str]] = mapped_column(String(40))
    nationality: Mapped[str] = mapped_column(String(80), default="Bangladesh")
    date_of_birth: Mapped[Optional[date]] = mapped_column(Date)
    city: Mapped[Optional[str]] = mapped_column(String(120))
    # Academics
    highest_qualification: Mapped[Optional[str]] = mapped_column(String(120))
    major: Mapped[Optional[str]] = mapped_column(String(160))
    institution: Mapped[Optional[str]] = mapped_column(String(200))
    cgpa: Mapped[Optional[float]] = mapped_column(Float)
    cgpa_scale: Mapped[Optional[float]] = mapped_column(Float, default=4.0)
    graduation_year: Mapped[Optional[int]] = mapped_column(Integer)
    #: Campaign 75. "3" and "4" are the answer that decides whether a Bangladeshi bachelor's is even
    #: comparable with a programme that asks for four years, and the old profile could not express
    #: it - so the engine had no choice but to assume. NULL means the student has not said.
    qualification_duration_years: Mapped[Optional[float]] = mapped_column(Float)
    #: Where the qualification was awarded (ISO 3166-1 alpha-2 or a country name). This is what
    #: decides whether a Bangladesh-specific equivalency rule applies at all; NULL is "not stated",
    #: never "Bangladesh by default".
    awarding_country: Mapped[Optional[str]] = mapped_column(String(80))
    study_gap_years: Mapped[Optional[float]] = mapped_column(Float, default=0)
    backlogs: Mapped[Optional[int]] = mapped_column(Integer, default=0)
    completed_subjects: Mapped[List[str]] = mapped_column(JSONType, default=list)
    # Tests
    english_test: Mapped[Optional[str]] = mapped_column(String(40))
    ielts_overall: Mapped[Optional[float]] = mapped_column(Float)
    ielts_lowest_band: Mapped[Optional[float]] = mapped_column(Float)
    toefl_ibt: Mapped[Optional[float]] = mapped_column(Float)
    pte_academic: Mapped[Optional[float]] = mapped_column(Float)
    duolingo: Mapped[Optional[float]] = mapped_column(Float)
    moi_available: Mapped[bool] = mapped_column(default=False)
    gre_score: Mapped[Optional[str]] = mapped_column(String(40))
    gmat_score: Mapped[Optional[str]] = mapped_column(String(40))
    # Experience & research
    work_experience_years: Mapped[Optional[float]] = mapped_column(Float, default=0)
    job_title: Mapped[Optional[str]] = mapped_column(String(160))
    research_experience: Mapped[Optional[str]] = mapped_column(Text)
    publications_count: Mapped[Optional[int]] = mapped_column(Integer, default=0)
    research_interests: Mapped[List[str]] = mapped_column(JSONType, default=list)
    projects: Mapped[Optional[str]] = mapped_column(Text)
    # Preferences
    budget_per_year: Mapped[Optional[float]] = mapped_column(Float)
    budget_currency: Mapped[str] = mapped_column(String(8), default="USD")
    funding_source: Mapped[Optional[str]] = mapped_column(String(120))
    preferred_countries: Mapped[List[str]] = mapped_column(JSONType, default=list)
    preferred_universities: Mapped[List[str]] = mapped_column(JSONType, default=list)
    target_degree_level: Mapped[Optional[str]] = mapped_column(String(20))
    target_discipline: Mapped[Optional[str]] = mapped_column(String(160))
    target_intake: Mapped[Optional[str]] = mapped_column(String(60))
    career_goal: Mapped[Optional[str]] = mapped_column(Text)
    consent_marketing: Mapped[bool] = mapped_column(default=False)
    source: Mapped[str] = mapped_column(String(40), default="WEBSITE")


class Lead(Base, TimestampMixin):
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160))
    phone: Mapped[str] = mapped_column(String(40), index=True)
    email: Mapped[Optional[str]] = mapped_column(String(200))
    message: Mapped[Optional[str]] = mapped_column(Text)
    interest_country: Mapped[Optional[str]] = mapped_column(String(120))
    interest_degree: Mapped[Optional[str]] = mapped_column(String(40))
    interest_subject: Mapped[Optional[str]] = mapped_column(String(160))
    intake: Mapped[Optional[str]] = mapped_column(String(60))
    source: Mapped[str] = mapped_column(String(40), default="WEBSITE")
    # WEBSITE / WHATSAPP / FACEBOOK / MESSENGER / GOOGLE_ADS / EVENT / REFERRAL / WALK_IN
    channel_detail: Mapped[Optional[str]] = mapped_column(String(160))
    campaign_id: Mapped[Optional[int]] = mapped_column(ForeignKey("ad_campaigns.id"), index=True)
    utm: Mapped[dict] = mapped_column(JSONType, default=dict)
    page_path: Mapped[Optional[str]] = mapped_column(String(300))
    student_profile_id: Mapped[Optional[int]] = mapped_column(ForeignKey("student_profiles.id"))
    stage: Mapped[str] = mapped_column(String(30), default="NEW", index=True)
    assigned_to: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    priority: Mapped[str] = mapped_column(String(20), default="NORMAL")
    next_action_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    #: Tri-state on purpose. True was affirmed through an explicit control; False was explicitly
    #: declined; NULL means no evidence either way (every historical row, and any record created
    #: by a path that is not a consent form, such as an inbound WhatsApp message). The old
    #: ``default=True`` fabricated consent for records nobody ever asked.
    consent_contact: Mapped[Optional[bool]] = mapped_column(default=None)


class Appointment(Base, TimestampMixin):
    __tablename__ = "appointments"
    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160))
    phone: Mapped[str] = mapped_column(String(40))
    email: Mapped[Optional[str]] = mapped_column(String(200))
    service_type: Mapped[str] = mapped_column(String(60), default="CAREER_COUNSELING")
    counselor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    counselor_name: Mapped[Optional[str]] = mapped_column(String(160))
    scheduled_date: Mapped[date] = mapped_column(Date)
    scheduled_time: Mapped[str] = mapped_column(String(20))
    mode: Mapped[str] = mapped_column(String(20), default="OFFLINE")
    status: Mapped[str] = mapped_column(String(20), default="REQUESTED")
    notes: Mapped[Optional[str]] = mapped_column(Text)
    lead_id: Mapped[Optional[int]] = mapped_column(ForeignKey("leads.id"))
    #: Same tri-state as ``Lead.consent_contact``. A booking form asks for consent explicitly.
    consent_contact: Mapped[Optional[bool]] = mapped_column(default=None)


class Application(Base, TimestampMixin):
    __tablename__ = "applications"
    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    student_profile_id: Mapped[int] = mapped_column(ForeignKey("student_profiles.id"), index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id"), index=True)
    intake_label: Mapped[Optional[str]] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(40), default="PLANNING", index=True)
    counselor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    decision_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    notes: Mapped[Optional[str]] = mapped_column(Text)


class ApplicationStatusHistory(Base, TimestampMixin):
    __tablename__ = "application_status_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id"), index=True)
    from_status: Mapped[Optional[str]] = mapped_column(String(40))
    to_status: Mapped[str] = mapped_column(String(40))
    changed_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    note: Mapped[Optional[str]] = mapped_column(Text)


class Document(Base, TimestampMixin):
    """§57/§90 - metadata only; files live in private object storage behind signed URLs."""
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_profile_id: Mapped[int] = mapped_column(ForeignKey("student_profiles.id"), index=True)
    doc_type: Mapped[str] = mapped_column(String(60))
    storage_key: Mapped[str] = mapped_column(String(400))
    original_filename: Mapped[Optional[str]] = mapped_column(String(300))
    mime_type: Mapped[Optional[str]] = mapped_column(String(120))
    size_bytes: Mapped[Optional[int]] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), default="UPLOADED")
    review_note: Mapped[Optional[str]] = mapped_column(Text)
    expires_at: Mapped[Optional[date]] = mapped_column(Date)


class Brochure(Base, TimestampMixin):
    """§38 - personalized, versioned, source-backed degree brochure."""
    __tablename__ = "brochures"
    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    student_name: Mapped[str] = mapped_column(String(160))
    student_profile_id: Mapped[Optional[int]] = mapped_column(ForeignKey("student_profiles.id"))
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id"), index=True)
    degree_level: Mapped[str] = mapped_column(String(20))
    target_intake: Mapped[Optional[str]] = mapped_column(String(60))
    version: Mapped[int] = mapped_column(Integer, default=1)
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)
    generated_by: Mapped[str] = mapped_column(String(40), default="WEBSITE")
    downloads: Mapped[int] = mapped_column(Integer, default=0)


class WhatsAppContact(Base, TimestampMixin):
    __tablename__ = "whatsapp_contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    wa_id: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    profile_name: Mapped[Optional[str]] = mapped_column(String(160))
    lead_id: Mapped[Optional[int]] = mapped_column(ForeignKey("leads.id"))
    opted_in: Mapped[bool] = mapped_column(default=True)


class WhatsAppConversation(Base, TimestampMixin):
    __tablename__ = "whatsapp_conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("whatsapp_contacts.id"), index=True)
    state: Mapped[str] = mapped_column(String(60), default="MENU")
    context: Mapped[dict] = mapped_column(JSONType, default=dict)
    handed_off: Mapped[bool] = mapped_column(default=False)
    assigned_to: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    last_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class WhatsAppMessage(Base, TimestampMixin):
    __tablename__ = "whatsapp_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("whatsapp_conversations.id"), index=True)
    direction: Mapped[str] = mapped_column(String(10))  # IN / OUT
    body: Mapped[str] = mapped_column(Text)
    intent: Mapped[Optional[str]] = mapped_column(String(60))
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)


class DataVerification(Base, TimestampMixin):
    """§39/§70 - field-level provenance + conflict register."""
    __tablename__ = "data_verifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(60), index=True)
    entity_id: Mapped[int] = mapped_column(Integer, index=True)
    field_name: Mapped[str] = mapped_column(String(80))
    #: The value the evidence attests to, in full (C2-10). This was ``String(400)``, and every
    #: writer clipped to fit it, so a claim about a long field (an ``overview``, a serialised
    #: ``other_fees`` map) recorded a *prefix*. The derivation then compared the prefix with the
    #: whole stored value, disagreed, and withheld the record for ever - with no way to register
    #: evidence that would agree, because the column could not hold it. Evidence is the input to a
    #: trust decision, so it is stored exactly as the value was, without a length budget.
    field_value: Mapped[Optional[str]] = mapped_column(Text)
    source_url: Mapped[Optional[str]] = mapped_column(String(600))
    source_type: Mapped[str] = mapped_column(String(60), default="TIER_1_OFFICIAL_UNIVERSITY")
    retrieved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    verified_by: Mapped[Optional[str]] = mapped_column(String(160))
    review_due_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    #: Defaults to NEEDS_REVIEW, never VERIFIED (W12). A register row created without an explicit
    #: decision is a claim awaiting one; a VERIFIED default meant every insert by any code path
    #: that forgot to pass a status silently certified the field.
    status: Mapped[str] = mapped_column(String(20), default="NEEDS_REVIEW")
    conflict_with: Mapped[Optional[str]] = mapped_column(Text)
    #: The sentence on the official page that states this claim's value (Campaign 68). The first
    #: preparation stored the first 600 characters of the page instead, which on every real
    #: institutional site is a masthead, a cookie banner and a menu: 0 of 73 prepared facts had
    #: their supporting sentence inside it. NULL means no excerpt was captured - it never means
    #: "no excerpt needed", and it is never filled with invented text.
    evidence_excerpt: Mapped[Optional[str]] = mapped_column(Text)
    #: Where on the page it was found: the heading trail and the block's position within the page.
    evidence_location: Mapped[Optional[str]] = mapped_column(String(300))
    #: EXTRACTED / NOT_FOUND / BOILERPLATE_ONLY / NO_CONTENT. A failure is recorded as itself so a
    #: reviewer can tell "the page does not say this" from "nobody has looked yet".
    evidence_status: Mapped[Optional[str]] = mapped_column(String(40))
    #: Fingerprint of the prose the excerpt was taken from. It differs from the snapshot's
    #: ``text_hash`` when the page changed between capture and excerpting - the reviewer sees that
    #: the quotation comes from a later reading than the stored snapshot.
    evidence_text_hash: Mapped[Optional[str]] = mapped_column(String(64))
    #: The country whose section the passage sits in, when a page groups requirements by applicant
    #: country. "Slovenia" here means the sentence is about Slovenian applicants and cannot support
    #: an unscoped claim - and never a Bangladesh claim (Campaign 68 measured this on Coventry's
    #: country-by-country table, where "6.0" sits under Slovenia and "2.5" under Germany's Abitur).
    evidence_scope: Mapped[Optional[str]] = mapped_column(String(80))
    #: When the excerpt was taken. Later than ``retrieved_at`` whenever a fresh observation was
    #: needed; the original snapshot is left exactly as it was.
    evidence_captured_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    #: The ``evidence_text_hash`` at the moment a reviewer approved this claim (Campaign 77). An
    #: approval is bound to the sentence that was read: when a later capture records different prose,
    #: ``verification_policy`` reports PASSAGE_CHANGED and the value stops being presented as current
    #: until somebody reads the new wording. NULL means the approval predates this binding or the
    #: claim carried no captured passage, and it never means "any wording will do".
    reviewed_evidence_hash: Mapped[Optional[str]] = mapped_column(String(64))


class CatalogueChange(Base, TimestampMixin):
    """W13 - one factual change to a catalogue record, with the value it replaced.

    The audit log answers "who did what". It cannot answer "what did this field say before, and
    which version did students see", because it stores decisions rather than values. Without that,
    a corrected tuition figure overwrites the only copy of the old one and a dispute becomes
    unresolvable.

    A row here is written **before** the new value is presented as current, keeps both values and
    the source each came from, and carries an explicit review state. ``version`` is a per-entity
    sequence so "the third change to this programme's tuition" is expressible without relying on
    timestamps that two workers can produce out of order.
    """
    __tablename__ = "catalogue_changes"
    #: A version number identifies one change to one field of one record. Declared on the model as
    #: well as in the migration so ``create_all`` (tests, fresh local databases) and Alembic agree,
    #: and so the uniqueness holds even for writers that bypass ``services.catalogue_changes``.
    __table_args__ = (
        Index("uq_catalogue_changes_version", "entity_type", "entity_id", "field_name",
              "version", unique=True),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(60), index=True)
    entity_id: Mapped[int] = mapped_column(Integer, index=True)
    field_name: Mapped[str] = mapped_column(String(80), index=True)
    previous_value: Mapped[Optional[str]] = mapped_column(String(600))
    new_value: Mapped[Optional[str]] = mapped_column(String(600))
    #: MATERIAL | SUSPICIOUS. Formatting-only differences are never stored.
    classification: Mapped[str] = mapped_column(String(20), default="MATERIAL", index=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(600))
    source_type: Mapped[Optional[str]] = mapped_column(String(60))
    retrieved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    #: Who or what produced the new value: an importer reference, or a staff address.
    actor: Mapped[Optional[str]] = mapped_column(String(160))
    #: PENDING | APPROVED | REJECTED | SUPERSEDED
    status: Mapped[str] = mapped_column(String(20), default="PENDING", index=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String(160))
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    decision_note: Mapped[Optional[str]] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    batch_id: Mapped[Optional[int]] = mapped_column(ForeignKey("import_batches.id"), index=True)
    verification_id: Mapped[Optional[int]] = mapped_column(ForeignKey("data_verifications.id"))


class SearchQueryLog(Base, TimestampMixin):
    """§93 - what students actually want."""
    __tablename__ = "search_queries"
    id: Mapped[int] = mapped_column(primary_key=True)
    query: Mapped[Optional[str]] = mapped_column(String(300))
    country: Mapped[Optional[str]] = mapped_column(String(120))
    degree_level: Mapped[Optional[str]] = mapped_column(String(40))
    subject: Mapped[Optional[str]] = mapped_column(String(160))
    intake: Mapped[Optional[str]] = mapped_column(String(60))
    results_count: Mapped[int] = mapped_column(Integer, default=0)
    channel: Mapped[str] = mapped_column(String(30), default="WEBSITE")


#: The analytics event name column, named once so the request boundary and the database agree.
#:
#: PostgreSQL enforces ``VARCHAR(80)`` and SQLite does not, so an unbounded request field produced
#: a 200 in tests and a 500 in production (F-5). Every writer of this column validates against this
#: constant, and any *composed* name (the conversion relay prefixes ``conversion_``) must fit inside
#: it as a whole - see ``integrations.CONVERSION_EVENT_NAME_MAX``.
ANALYTICS_EVENT_NAME_MAX = 80


class AnalyticsEvent(Base, TimestampMixin):
    __tablename__ = "analytics_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(ANALYTICS_EVENT_NAME_MAX), index=True)
    path: Mapped[Optional[str]] = mapped_column(String(300))
    entity_type: Mapped[Optional[str]] = mapped_column(String(60))
    entity_id: Mapped[Optional[int]] = mapped_column(Integer)
    campaign_id: Mapped[Optional[int]] = mapped_column(ForeignKey("ad_campaigns.id"))
    utm: Mapped[dict] = mapped_column(JSONType, default=dict)
    meta: Mapped[dict] = mapped_column(JSONType, default=dict)

    @validates("name")
    def _validate_name(self, _key: str, value: Optional[str]) -> str:
        """Refuse an over-long event name at the model, not only at the request schema (F-5).

        The two backends disagreed about this column: PostgreSQL raised on a value longer than the
        declared width and SQLite stored it silently. A writer that bypasses the request schemas
        (a script, a task, a test helper) must get the same answer on both, and it must not be a
        500 in production while the suite stays green.
        """
        text = "" if value is None else str(value)
        if len(text) > ANALYTICS_EVENT_NAME_MAX:
            raise ValueError(
                f"analytics event names are limited to {ANALYTICS_EVENT_NAME_MAX} characters "
                f"(got {len(text)})"
            )
        return text


class AuditLog(Base, TimestampMixin):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    actor_email: Mapped[Optional[str]] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(80))
    entity_type: Mapped[Optional[str]] = mapped_column(String(60))
    entity_id: Mapped[Optional[int]] = mapped_column(Integer)
    detail: Mapped[dict] = mapped_column(JSONType, default=dict)
    ip_address: Mapped[Optional[str]] = mapped_column(String(60))


class PendingObjectDeletion(Base, TimestampMixin):
    """A durable outbox entry for one stored object that must be destroyed.

    Erasure deletes database rows inside a transaction but cannot delete object-storage bytes
    transactionally. Deleting the object before the commit would mean a rollback restores rows
    whose files are already gone; deleting it after an unverified call could leave the bytes in
    place while the operation reports success. So the key is written here *inside* the
    transaction and the object is removed afterwards, with the row surviving until the backend
    confirms the object is gone.

    Deliberately minimal: a storage key and processing state. No name, email, phone, filename
    or document type is copied here - the key is the least information that can identify the
    object, and the row is removed once deletion is confirmed.
    """
    __tablename__ = "pending_object_deletions"
    id: Mapped[int] = mapped_column(primary_key=True)
    storage_key: Mapped[str] = mapped_column(String(400), unique=True, index=True)
    reason: Mapped[str] = mapped_column(String(60), default="PROFILE_ERASED")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_error: Mapped[Optional[str]] = mapped_column(String(200))


class Notification(Base, TimestampMixin):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(20), default="WEBSITE")  # WHATSAPP/EMAIL/SMS/WEBSITE
    recipient: Mapped[str] = mapped_column(String(200))
    trigger: Mapped[str] = mapped_column(String(60))
    title: Mapped[Optional[str]] = mapped_column(String(200))
    body: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="QUEUED")
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # routing + read state so both the student portal and staff inbox can use one table
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    student_profile_id: Mapped[Optional[int]] = mapped_column(ForeignKey("student_profiles.id"), index=True)
    entity_type: Mapped[Optional[str]] = mapped_column(String(40))
    entity_id: Mapped[Optional[int]] = mapped_column(Integer)
    action_url: Mapped[Optional[str]] = mapped_column(String(400))
    severity: Mapped[str] = mapped_column(String(20), default="INFO")  # INFO/WARNING/CRITICAL
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class ShortlistItem(Base, TimestampMixin):
    """§30 - a shortlist that survives switching device, once the student has a profile."""
    __tablename__ = "shortlist_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_profile_id: Mapped[int] = mapped_column(ForeignKey("student_profiles.id"), index=True)
    entity_type: Mapped[str] = mapped_column(String(30), index=True)  # program/university/scholarship
    entity_id: Mapped[int] = mapped_column(Integer, index=True)
    slug: Mapped[str] = mapped_column(String(220))
    label: Mapped[str] = mapped_column(String(300))
    meta: Mapped[Optional[dict]] = mapped_column(JSONType, default=dict)
    note: Mapped[Optional[str]] = mapped_column(Text)
    priority: Mapped[int] = mapped_column(Integer, default=0)


class ImportBatch(Base, TimestampMixin):
    """A staged data load. Nothing reaches a live table until a human commits the batch.

    The platform's integrity rule is that every important field carries a source and that
    conflicting sources are surfaced rather than silently overwritten. A bulk importer that
    wrote straight into `universities` would break both, so uploads land here first: rows are
    parsed, matched against existing records, diffed field by field, and classified as
    CREATE / UPDATE / CONFLICT / UNCHANGED for review.
    """
    __tablename__ = "import_batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    entity_type: Mapped[str] = mapped_column(String(40), index=True)   # country|university|program|scholarship
    filename: Mapped[Optional[str]] = mapped_column(String(300))
    source_url: Mapped[Optional[str]] = mapped_column(String(600))
    source_type: Mapped[str] = mapped_column(String(60), default="TIER_1_OFFICIAL_UNIVERSITY")
    retrieved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="STAGED", index=True)  # STAGED|COMMITTED|DISCARDED
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    created_rows: Mapped[int] = mapped_column(Integer, default=0)
    updated_rows: Mapped[int] = mapped_column(Integer, default=0)
    conflict_rows: Mapped[int] = mapped_column(Integer, default=0)
    skipped_rows: Mapped[int] = mapped_column(Integer, default=0)
    uploaded_by: Mapped[Optional[str]] = mapped_column(String(160))
    committed_by: Mapped[Optional[str]] = mapped_column(String(160))
    committed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    rows: Mapped[List["ImportRow"]] = relationship(back_populates="batch",
                                                   cascade="all, delete-orphan")


class ImportRow(Base, TimestampMixin):
    """One staged record, with the field-level diff that review is based on."""
    __tablename__ = "import_rows"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id"), index=True)
    line_number: Mapped[int] = mapped_column(Integer, default=0)
    natural_key: Mapped[Optional[str]] = mapped_column(String(300), index=True)
    action: Mapped[str] = mapped_column(String(20), default="CREATE", index=True)
    target_id: Mapped[Optional[int]] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)
    # field -> {"current":…, "incoming":…, "conflict":bool}
    diff: Mapped[dict] = mapped_column(JSONType, default=dict)
    errors: Mapped[List[str]] = mapped_column(JSONType, default=list)
    decision: Mapped[str] = mapped_column(String(20), default="PENDING", index=True)  # PENDING|APPROVE|SKIP
    applied: Mapped[bool] = mapped_column(Boolean, default=False)
    message: Mapped[Optional[str]] = mapped_column(Text)
    batch: Mapped[ImportBatch] = relationship(back_populates="rows")


class KnowledgeChunk(Base, TimestampMixin):
    """§85 - retrieval corpus for the assistant. Built only from our own verified records,
    so the assistant can cite a source for every sentence it grounds an answer on."""
    __tablename__ = "knowledge_chunks"
    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(40), index=True)
    entity_id: Mapped[int] = mapped_column(Integer, index=True)
    slug: Mapped[Optional[str]] = mapped_column(String(220), index=True)
    title: Mapped[str] = mapped_column(String(300))
    content: Mapped[str] = mapped_column(Text)
    url_path: Mapped[Optional[str]] = mapped_column(String(300))
    source_url: Mapped[Optional[str]] = mapped_column(String(600))
    source_type: Mapped[Optional[str]] = mapped_column(String(60))
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    confidence: Mapped[Optional[str]] = mapped_column(String(30))
    #: DEMO for passages built from demonstration/seed records. The verification policy refuses
    #: these outright, so a well-written placeholder paragraph can never be quoted as official.
    provenance: Mapped[Optional[str]] = mapped_column(String(20), index=True)
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    # Sparse lexical vector (term -> weight). On PostgreSQL an additional pgvector
    # column is created by the migration and used in preference to this.
    lexical_vector: Mapped[Optional[dict]] = mapped_column(JSONType, default=dict)
    embedding: Mapped[Optional[list]] = mapped_column(JSONType, default=list)
    # Which vectoriser produced `embedding`. A provider or dimension change makes stored
    # vectors incomparable, so the admin screen reports drift instead of silently degrading.
    embedding_model: Mapped[Optional[str]] = mapped_column(String(80), index=True)
    embedding_dim: Mapped[Optional[int]] = mapped_column(Integer)


class AssistantSession(Base, TimestampMixin):
    """W4 - a server-owned assistant session.

    ``sid`` is a non-secret database/audit reference. ``credential_hash`` is a keyed hash of
    the browser credential; the raw value is never stored. Ownership is explicit, and a
    profile FK is ``RESTRICT`` so deleting a profile cannot silently turn a profile-bound
    session into an anonymous one - the erasure path must revoke first.
    """
    __tablename__ = "assistant_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    sid: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    credential_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    credential_generation: Mapped[int] = mapped_column(Integer, default=0)
    ownership: Mapped[str] = mapped_column(String(20), default="ANONYMOUS", index=True)
    student_profile_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("student_profiles.id", ondelete="RESTRICT"), index=True)
    #: Keyed fingerprint of the portal profile token that established this binding. It is
    #: compared on every profile-bound ask so a stale session cannot keep serving profile A
    #: after the browser has switched to B. The raw token is never stored.
    profile_token_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    absolute_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    revoked_reason: Mapped[Optional[str]] = mapped_column(String(60))
    #: W5 - structured conversation context slots (schema-versioned, allowlisted, bounded).
    #: Owned by ``app.services.context_slots``; never written from client input. NULL means no
    #: context yet, which is also what every session created before W5 has.
    context_json: Mapped[Optional[dict]] = mapped_column(JSONType)
    #: Compare-and-swap counter for ``context_json``. A write only lands when the value it read
    #: is still current, so two concurrent turns cannot silently overwrite each other.
    context_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class AssistantConversation(Base, TimestampMixin):
    """§85 - every assistant exchange is retained with the tools it called and the
    sources it cited, so an answer can be audited after the fact."""
    __tablename__ = "assistant_conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(String(80), index=True)
    #: Verified server-owned session (W4). Legacy client ids leave this NULL and never
    #: establish ownership or permission.
    session_ref_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("assistant_sessions.id", ondelete="SET NULL"), index=True)
    student_profile_id: Mapped[Optional[int]] = mapped_column(ForeignKey("student_profiles.id"))
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    intent: Mapped[Optional[str]] = mapped_column(String(60))
    tools_used: Mapped[Optional[list]] = mapped_column(JSONType, default=list)
    sources: Mapped[Optional[list]] = mapped_column(JSONType, default=list)
    grounded: Mapped[bool] = mapped_column(default=True)
    escalated: Mapped[bool] = mapped_column(default=False)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer)
    rating: Mapped[Optional[int]] = mapped_column(Integer)


class SourceCheck(Base, TimestampMixin):
    """
    One row per distinct citation URL, not per field.

    The ratio is the whole point: 2,385 unverified field claims across 58 URLs. A verifier
    who works field by field faces an impossible list; a verifier who works page by page
    opens 58 pages and confirms everything each one supports. This table is the page-level
    view, and the place an automated reachability check records what it found.

    `state` deliberately separates two things that look alike and are not:
      OK          - the page answered successfully
      BROKEN      - the server answered, and said the page is gone or erroring
      UNREACHABLE - we could not reach it at all (DNS, timeout, no egress)
      UNCHECKED   - never looked
    UNREACHABLE must never be presented as BROKEN. A sandbox with no outbound network
    would otherwise mark every citation on the platform as dead.
    """
    __tablename__ = "source_checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(600), unique=True, index=True)
    state: Mapped[str] = mapped_column(String(20), default="UNCHECKED", index=True)
    http_status: Mapped[Optional[int]] = mapped_column(Integer)
    final_url: Mapped[Optional[str]] = mapped_column(String(600))
    note: Mapped[Optional[str]] = mapped_column(String(300))
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


#: The kinds of applicant condition an institution publishes that are neither an admissions page nor
#: an eligibility verdict. Kept as a small closed vocabulary so the reader can render each kind
#: without asking what a free-text rule meant; an unrecognised kind is reported, never guessed at.
CONSTRAINT_KINDS = (
    "STUDY_GAP_MAX_YEARS",
    "FOUNDATION_REQUIRED",
    "DEGREE_RECOGNITION_REQUIRED",
    "SUBJECT_REQUIREMENT",
    "MINIMUM_GRADE",
)


class AdmissionConstraint(Base, TimestampMixin):
    """A nationality-scoped admission condition an institution publishes (Campaign 27).

    Debrecen's rule is the example that forced this table into existence: a Bangladeshi applicant's
    study gap may be at most two years for foundation/undergraduate entry, four for graduate entry and
    six for medical programmes. None of `bangladesh_eligibility`'s four statuses can hold that
    without lying - "eligible" is false for a seven-year gap, "not verified" is false when the rule is
    published verbatim, and "restricted" alone loses the number a student needs.

    So the rule lives here, structured, and the *claim* that backs it lives in the verification
    register like every other fact:

    * ``verification_id`` points at a `DataVerification` row whose ``field_name`` is
      ``admission_constraints`` and whose ``field_value`` is the institution's own wording. The
      review workflow, the reviewer gate, the audit trail and the derivation are therefore unchanged:
      a constraint is student-facing only when its claim is ``VERIFIED``.
    * ``nationality_iso2`` is ``NULL`` for "all international applicants" and ISO 3166-1 alpha-2 when
      the institution names a nationality. A Bangladesh-specific rule is never generalised to every
      applicant, and a general rule is never presented as a Bangladesh-specific one.
    * ``value_int`` holds the comparable number (years, for a study-gap rule) and ``official_label``
      the institution's own phrase, because the phrase is what a dispute is argued against.
    """
    __tablename__ = "admission_constraints"

    id: Mapped[int] = mapped_column(primary_key=True)
    verification_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("data_verifications.id", ondelete="SET NULL"), index=True)
    entity_type: Mapped[str] = mapped_column(String(40), default="university", index=True)
    entity_id: Mapped[int] = mapped_column(Integer, index=True)
    #: NULL = applies to every international applicant; otherwise an ISO 3166-1 alpha-2 code.
    nationality_iso2: Mapped[Optional[str]] = mapped_column(String(2), index=True)
    constraint_kind: Mapped[str] = mapped_column(String(40), index=True)
    #: Which admissions level the rule is stated for, when the institution scopes it that way.
    admissions_level: Mapped[Optional[str]] = mapped_column(String(20))
    value_int: Mapped[Optional[int]] = mapped_column(Integer)
    value_text: Mapped[Optional[str]] = mapped_column(String(200))
    official_label: Mapped[str] = mapped_column(String(300))
    evidence_excerpt: Mapped[Optional[str]] = mapped_column(Text)
    source_url: Mapped[Optional[str]] = mapped_column(String(600))
    source_type: Mapped[Optional[str]] = mapped_column(String(60))
    retrieved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class AutomationRun(Base, TimestampMixin):
    """One execution of the external operations scheduler, recorded so a failure is visible (C77).

    Render's Free tier sleeps, so the schedule cannot be trusted to an in-process thread; an outside
    caller (Google Apps Script) drives the maintenance jobs instead. That caller is another machine,
    so "did the job run, and did it work?" has to be answerable from the database rather than from a
    log line nobody reads. Each signed request becomes exactly one row here.

    **Idempotency and replay.** ``execution_id`` is the caller's request id and is unique: a retried
    delivery of the same request returns the first run's result instead of doing the work twice, and
    a body replayed with a new request id but a stale timestamp is refused before it reaches this
    table. The scheduler's jobs are individually idempotent, and this row is the second lock.

    **What it deliberately does not hold.** No secret, no token, no student data. ``diagnostic`` is
    the jobs' own result summaries, already sanitized by ``tasks``; ``error_category`` is a short
    enum-ish label ("JOB_FAILED", "TIMEOUT", ...) so a dashboard can group failures without parsing
    free text.
    """
    __tablename__ = "automation_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: The caller-supplied request id (UUID-ish). Unique: one request, one execution, ever.
    execution_id: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    #: Who called: "GOOGLE_APPS_SCRIPT" today; a label rather than an auth fact.
    source: Mapped[str] = mapped_column(String(40), default="GOOGLE_APPS_SCRIPT")
    #: Comma-separated task names actually attempted, in order.
    tasks: Mapped[str] = mapped_column(String(400), default="")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    #: OK | FAILED | PARTIAL | REFUSED | IDEMPOTENT
    status: Mapped[str] = mapped_column(String(20), default="OK", index=True)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)
    #: A short, groupable label for a dashboard; never a stack trace.
    error_category: Mapped[Optional[str]] = mapped_column(String(40))
    #: Per-task result summaries. Sanitized by the tasks themselves; no secret is added here.
    diagnostic: Mapped[Optional[dict]] = mapped_column(JSONType)

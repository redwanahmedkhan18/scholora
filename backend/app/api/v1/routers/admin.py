"""Admin / counselor API: auth, dashboards, generic CMS CRUD, verification queue, analytics."""
from __future__ import annotations

import logging
import math
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, TypeVar

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from slugify import slugify
from sqlalchemy import (
    ARRAY,
    JSON,
    BigInteger,
    Float,
    Integer,
    Numeric,
    SmallInteger,
    func,
    select,
    text,
)
from sqlalchemy.exc import DataError, ProgrammingError, StatementError
from sqlalchemy.orm import Session

from app.api import serializers as S
from app.core import validation
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import (
    MFA_CHALLENGE_SCOPE,
    MFA_ENROLMENT_SCOPE,
    ROLE_HIERARCHY,
    current_user,
    require_role,
    require_staff,
)
from app.core.origins import require_public_origin
from app.core.security import create_access_token, verify_password
from app.models.content import (
    AdCampaign,
    BlogPost,
    Event,
    EventRegistration,
    Faq,
    HomepageSection,
    HomepageSlide,
    Service,
    SiteSetting,
    SuccessStory,
)
from app.models.crm import (
    AnalyticsEvent,
    Application,
    ApplicationStatusHistory,
    Appointment,
    AssistantConversation,
    AuditLog,
    Brochure,
    DataVerification,
    Document,
    Lead,
    Notification,
    PendingObjectDeletion,
    SearchQueryLog,
    ShortlistItem,
    StudentProfile,
    User,
    WhatsAppConversation,
)
from app.models.education import (
    Country,
    Department,
    Faculty,
    Professor,
    Program,
    ProgramIntake,
    ProgramRequirement,
    Publication,
    ResearchArea,
    Scholarship,
    University,
    UniversityPartnership,
    UniversityRanking,
)
from app.services import catalogue_writes, erasure, read_audit, review

router = APIRouter(tags=["admin"])

log = logging.getLogger(__name__)

_T = TypeVar("_T")

# key -> (model, slug source field or None, searchable fields)
RESOURCES: Dict[str, Any] = {
    "homepage-slides": (HomepageSlide, None, ["title", "key"]),
    "homepage-sections": (HomepageSection, None, ["key", "title"]),
    "countries": (Country, "name", ["name", "slug"]),
    "universities": (University, "name", ["name", "city"]),
    "university-rankings": (UniversityRanking, None, ["provider"]),
    "faculties": (Faculty, "name", ["name", "kind"]),
    "departments": (Department, "name", ["name"]),
    "programs": (Program, "name", ["name", "discipline"]),
    "program-requirements": (ProgramRequirement, None, []),
    "program-intakes": (ProgramIntake, None, ["label"]),
    "scholarships": (Scholarship, "name", ["name", "provider"]),
    "professors": (Professor, "full_name", ["full_name", "title"]),
    "publications": (Publication, None, ["title"]),
    "services": (Service, "title", ["title"]),
    "success-stories": (SuccessStory, "student_name", ["student_name", "university_name"]),
    "events": (Event, "title", ["title"]),
    "blog-posts": (BlogPost, "title", ["title"]),
    "faqs": (Faq, None, ["question"]),
    "campaigns": (AdCampaign, "name", ["name"]),
    "leads": (Lead, None, ["full_name", "phone", "reference"]),
    "appointments": (Appointment, None, ["full_name", "phone", "reference"]),
    "users": (User, None, ["full_name", "email"]),
    "partnerships": (UniversityPartnership, None, ["representative"]),
    "verifications": (DataVerification, None, ["entity_type", "field_name"]),
    "applications": (Application, None, ["reference", "status"]),
    "application-history": (ApplicationStatusHistory, None, ["to_status"]),
    "documents": (Document, None, ["doc_type", "original_filename", "status"]),
    "notifications": (Notification, None, ["title", "trigger", "recipient"]),
    "audit-logs": (AuditLog, None, ["actor_email", "action", "entity_type"]),
    "student-profiles": (StudentProfile, None, ["full_name", "email", "phone"]),
    "event-registrations": (EventRegistration, None, ["full_name", "email", "phone"]),
    "search-queries": (SearchQueryLog, None, ["query", "subject", "country"]),
    "shortlist-items": (ShortlistItem, None, ["label", "slug"]),
    "assistant-conversations": (AssistantConversation, None, ["question", "intent", "session_id"]),
    "brochures": (Brochure, None, ["student_name", "token"]),
    "research-areas": (ResearchArea, "name", ["name"]),
    "analytics-events": (AnalyticsEvent, None, ["name", "path"]),
    "pending-object-deletions": (PendingObjectDeletion, None, ["storage_key"]),
}

#: Columns that only the review path may set (W9/W12).
#:
#: ``confidence`` and its dates are decisions, not fields: they say a named person checked stated
#: evidence. The generic CRUD form takes any model attribute from the payload, so without this a
#: COUNSELOR could PUT ``{"confidence": "VERIFIED"}`` on a programme and the read-time policy would
#: present it to students as official - the entire verification workflow bypassed in one request.
#: Evidence columns (``source_url``, ``source_type``, ``retrieved_at``) stay writable: they support
#: a decision without making one.
TRUST_COLUMNS = frozenset({"confidence", "verified_at", "verified_by", "review_due_at"})

#: Resources whose *state* columns are review decisions and may not be set through CRUD.
REVIEW_STATE_COLUMNS = {"verifications": frozenset({"status"})}

# Resources that are records of what happened, not content. They must never be edited.
READ_ONLY_RESOURCES = {
    "audit-logs", "analytics-events", "search-queries", "assistant-conversations",
    "application-history",
    # A queued object deletion is outstanding privacy work, not editable content: staff can see
    # that it is pending, and cannot edit or delete the task out from under the retry job.
    "pending-object-deletions",
}

#: Resources whose *rows* are not editable through generic CRUD at all, because editing one is a
#: review decision and deleting one is a trust change (F-2, F-4).
#:
#: The verification register is an entity's entire evidence base, and the entity's own state is
#: derived from it. Three things followed from that and are closed here:
#:
#: * **Deleting a row restored trust.** A record holding a ``NEEDS_REVIEW`` fee and a VERIFIED
#:   duration could be promoted by deleting the fee row and then deciding the duration: the
#:   derivation saw only VERIFIED rows, so it said VERIFIED, and an unreviewed fee went public
#:   naming a reviewer who never saw it. Withdrawal is now an explicit transition with an actor
#:   and a reason (``POST /admin/verification/{id}/withdraw``), and it can only lower trust.
#: * **Evidence was rewritable.** ``field_value`` / ``source_url`` / ``source_type`` could be
#:   edited on a VERIFIED row by any review-rank role, so the value a reviewer actually approved
#:   was not the value the register recorded. The audit row kept field *names*, not values.
#: * **A refusal looked like success.** A blocked column returned 200 with no effect (F-8).
#:
#: Rows are still created here deliberately: a create can only ever add an unverified claim (the
#: status column is refused), which withholds trust rather than granting it.
REVIEW_ONLY_RESOURCES = frozenset({"verifications"})


class LoginIn(BaseModel):
    email: str
    password: str


@router.post("/auth/login")
def login(body: LoginIn, db: Session = Depends(get_db)):
    """Step 1. If the account has MFA enrolled, no token is issued here — the caller must
    complete POST /admin/auth/mfa/challenge with a TOTP or recovery code."""
    user = db.execute(select(User).where(User.email == body.email.lower().strip())).scalars().first()
    if not user or not verify_password(body.password, user.password_hash) or not user.is_active:
        raise HTTPException(401, "Invalid email or password")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if user.locked_until and user.locked_until > now:
        raise HTTPException(423, "Account temporarily locked. Try again shortly.")

    # A password published in the repository (in the seed data and, until now, on the login
    # screen) is not a credential. It is refused everywhere except an environment explicitly listed
    # as demo-safe (development/test/local), so a deployment that mis-sets ENVIRONMENT - staging,
    # a review app, a forgotten ENVIRONMENT=production - still cannot be entered with a public
    # secret. The operator rotates it with `python -m app.mgmt_admin --set-password`.
    from app.core import reviewer as reviewer_security

    if (not reviewer_security.environment_is_demo_safe()
            and body.password in settings.published_password_list):
        db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="LOGIN_REFUSED_DEFAULT_PASSWORD",
                        entity_type="users", entity_id=user.id))
        db.commit()
        raise HTTPException(
            403,
            "This account still uses a published default password. An operator must set a new "
            "password before it can sign in.",
        )

    if user.mfa_secret and user.mfa_confirmed_at:
        db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="LOGIN_MFA_REQUIRED"))
        db.commit()
        # A scoped, short-lived handle for step two. It is not a session: every authenticated
        # dependency refuses it, so a password alone still grants nothing.
        return {"mfa_required": True, "email": user.email,
                "challenge_token": create_access_token(
                    str(user.id), user.role,
                    extra={"scope": MFA_CHALLENGE_SCOPE, "jti": secrets.token_urlsafe(12),
                           "exp": datetime.now(timezone.utc)
                           + timedelta(seconds=max(1, settings.mfa_challenge_ttl_seconds))}),
                "challenge_expires_in": max(1, settings.mfa_challenge_ttl_seconds),
                "mfa_method": "totp",
                "message": ("Open your authenticator app and enter the current 6-digit code, "
                            "or one of your recovery codes.")}

    # Mandatory-MFA roles that have not enrolled get an enrolment-scoped token, never a
    # session. Previously this branch returned a full token with "mfa_recommended": true,
    # so the policy in MFA_REQUIRED_ROLES was advisory for everything except switching MFA
    # off - an ADMIN could run the whole back office having never set up a second factor.
    if user.role in settings.mfa_required_role_list:
        db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="LOGIN_MFA_ENROLMENT_REQUIRED",
                        entity_type="users", entity_id=user.id, detail={"role": user.role}))
        db.commit()
        return {
            "access_token": create_access_token(str(user.id), user.role,
                                                extra={"scope": MFA_ENROLMENT_SCOPE}),
            "token_type": "bearer",
            "mfa_required": False,
            "mfa_enrolment_required": True,
            "scope": MFA_ENROLMENT_SCOPE,
            "message": (f"Multi-factor authentication is mandatory for the {user.role} role. "
                        "This token only permits /admin/auth/mfa/enroll and /admin/auth/mfa/confirm."),
            "user": {"id": user.id, "email": user.email, "full_name": user.full_name,
                     "role": user.role, "mfa_enrolled": False},
        }

    user.failed_login_count = 0
    user.last_login_at = datetime.now(timezone.utc)
    db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="LOGIN"))
    db.commit()
    return {"access_token": create_access_token(str(user.id), user.role),
            "token_type": "bearer",
            "mfa_required": False,
            "mfa_enrolment_required": False,
            "mfa_recommended": False,
            "user": {"id": user.id, "email": user.email, "full_name": user.full_name,
                     "role": user.role, "mfa_enrolled": bool(user.mfa_confirmed_at)}}


@router.get("/auth/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "full_name": user.full_name, "role": user.role,
            "mfa_enrolled": bool(user.mfa_confirmed_at),
            "mfa_required": user.role in settings.mfa_required_role_list}


# ------------------------------------------------------------------ dashboard
@router.get("/dashboard")
def dashboard(db: Session = Depends(get_db), user: User = Depends(require_staff)):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    week = now - timedelta(days=7)

    def count(model, *where):
        stmt = select(func.count(model.id))
        for w in where:
            stmt = stmt.where(w)
        return db.execute(stmt).scalar_one()

    stage_rows = db.execute(select(Lead.stage, func.count(Lead.id)).group_by(Lead.stage)).all()
    source_rows = db.execute(select(Lead.source, func.count(Lead.id)).group_by(Lead.source)).all()
    top_searches = db.execute(
        select(SearchQueryLog.subject, SearchQueryLog.country, SearchQueryLog.degree_level,
               func.count(SearchQueryLog.id).label("n"))
        .group_by(SearchQueryLog.subject, SearchQueryLog.country, SearchQueryLog.degree_level)
        .order_by(func.count(SearchQueryLog.id).desc()).limit(10)).all()
    deadlines = db.execute(select(ProgramIntake).where(
        ProgramIntake.application_deadline.isnot(None),
        ProgramIntake.application_deadline >= now.date()).order_by(ProgramIntake.application_deadline).limit(8)).scalars().all()
    recent_leads = db.execute(select(Lead).order_by(Lead.created_at.desc()).limit(8)).scalars().all()
    campaigns = db.execute(select(AdCampaign)).scalars().all()
    lead_by_campaign = dict(db.execute(select(Lead.campaign_id, func.count(Lead.id))
                                       .group_by(Lead.campaign_id)).all())
    # ``recent_leads`` below is serialised with each lead's name, phone and email, so this
    # dashboard is a student-data read and is audited as one.
    _audit_read(db, user, "dashboard", "dashboard")
    return {
        "counters": {
            "new_leads": count(Lead, Lead.stage == "NEW"),
            "leads_7d": count(Lead, Lead.created_at >= week),
            "active_students": count(StudentProfile),
            "appointments": count(Appointment, Appointment.status.in_(["REQUESTED", "CONFIRMED"])),
            "applications": count(Application),
            "offers": count(Application, Application.status.in_(["CONDITIONAL_OFFER", "UNCONDITIONAL_OFFER"])),
            "visa_cases": count(Application, Application.status.in_(["VISA_PREPARATION", "VISA_SUBMITTED"])),
            "brochures": count(Brochure),
            "universities": count(University),
            "programs": count(Program),
            "scholarships": count(Scholarship),
            "professors": count(Professor),
            "whatsapp_open": count(WhatsAppConversation, WhatsAppConversation.handed_off.is_(True)),
            "needs_verification": count(DataVerification, DataVerification.status.in_(["NEEDS_REVIEW", "CONFLICTING", "OUTDATED"])),
        },
        "lead_pipeline": [{"stage": s, "count": c} for s, c in stage_rows],
        "lead_sources": [{"source": s, "count": c} for s, c in source_rows],
        "top_searches": [{"subject": s, "country": c, "degree_level": d, "count": n} for s, c, d, n in top_searches],
        "upcoming_deadlines": [{"label": i.label, "deadline": S._dt(i.application_deadline),
                                "program_id": i.program_id} for i in deadlines],
        "recent_leads": [S.lead(lead_row) for lead_row in recent_leads],
        "campaigns": [{**S.campaign(c, internal=True), "leads": lead_by_campaign.get(c.id, 0)} for c in campaigns],
    }


@router.get("/analytics")
def analytics(days: int = 30, db: Session = Depends(get_db), user: User = Depends(require_staff)):
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    events = db.execute(select(AnalyticsEvent.name, func.count(AnalyticsEvent.id))
                        .where(AnalyticsEvent.created_at >= since)
                        .group_by(AnalyticsEvent.name)).all()
    searches = db.execute(select(SearchQueryLog).where(SearchQueryLog.created_at >= since)).scalars().all()
    by_country: Dict[str, int] = {}
    by_subject: Dict[str, int] = {}
    by_degree: Dict[str, int] = {}
    for s in searches:
        if s.country:
            by_country[s.country] = by_country.get(s.country, 0) + 1
        if s.subject:
            by_subject[s.subject] = by_subject.get(s.subject, 0) + 1
        if s.degree_level:
            by_degree[s.degree_level] = by_degree.get(s.degree_level, 0) + 1
    return {"events": [{"name": n, "count": c} for n, c in events],
            "search_total": len(searches),
            "top_countries": [{"key": k, "count": v}
                              for k, v in sorted(by_country.items(), key=lambda kv: -kv[1])[:10]],
            "top_subjects": [{"key": k, "count": v}
                             for k, v in sorted(by_subject.items(), key=lambda kv: -kv[1])[:10]],
            "top_degrees": [{"key": k, "count": v}
                            for k, v in sorted(by_degree.items(), key=lambda kv: -kv[1])[:10]]}


# ------------------------------------------------------------------ settings
# The public contact details have their own validated endpoints as well as a place in the
# generic settings form. One row (SiteSetting id=1) stays the single source of truth: the
# header, footer, contact page, mobile navigation and WhatsApp button all read it through
# GET /public/contact, so there is no second copy to drift out of sync.
CONTACT_PHONE_FIELD = "Primary phone number"
CONTACT_FIELDS = ("phones", "emails", "whatsapp_number", "facebook_page_url")


class ContactSettingsIn(BaseModel):
    """The four published contact channels, validated and normalised before they are stored.

    Every rejection message is written for the administrator who typed the value, and the
    normalisation is shared with the generic settings endpoint so both routes agree.
    """

    primary_phone: str
    whatsapp_number: str
    email: str
    facebook_url: str
    office_address: Optional[str] = None
    office_hours: Optional[str] = None
    whatsapp_message: Optional[str] = None
    whatsapp_enabled: bool = True
    # The full list, so an administrator can retire a number that is no longer answered.
    # Omitting them keeps the stored extras (a caller that only edits the primary cannot
    # silently delete the office's second line); sending them replaces the list.
    extra_phones: Optional[list[str]] = None
    extra_emails: Optional[list[str]] = None

    @field_validator("extra_phones", mode="before")
    @classmethod
    def _extra_phones(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            value = value.splitlines()
        return validation.normalize_phone_list([str(v) for v in value], field="Additional phone number")

    @field_validator("extra_emails", mode="before")
    @classmethod
    def _extra_emails(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            value = value.splitlines()
        return validation.normalize_email_list([str(v) for v in value], field="Additional email address")

    @field_validator("primary_phone", mode="before")
    @classmethod
    def _primary_phone(cls, value: Any) -> str:
        return validation.normalize_phone(str(value or ""), field=CONTACT_PHONE_FIELD)

    @field_validator("whatsapp_number", mode="before")
    @classmethod
    def _whatsapp_number(cls, value: Any) -> str:
        return validation.normalize_phone(str(value or ""), field="WhatsApp number")

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, value: Any) -> str:
        return validation.normalize_email(str(value or ""), field="Public contact email")

    @field_validator("facebook_url", mode="before")
    @classmethod
    def _facebook_url(cls, value: Any) -> str:
        return validation.normalize_facebook_url(str(value or ""))


class ContactSettingsOut(BaseModel):
    primary_phone: str
    primary_phone_display: str
    extra_phones: list[str] = []
    whatsapp_number: str
    whatsapp_link_number: str
    email: str
    extra_emails: list[str] = []
    facebook_url: str
    office_address: Optional[str] = None
    office_hours: Optional[str] = None
    whatsapp_message: Optional[str] = None
    whatsapp_enabled: bool = True
    updated_at: Optional[str] = None


def contact_payload(row: SiteSetting) -> Dict[str, Any]:
    """Read the four published channels off the settings row, tolerating legacy values.

    A row seeded before this endpoint existed can hold something an entry form would reject
    (the shipped placeholder number, for instance). Reading never fails: unusable values are
    returned as-is so the administrator can see and correct them.
    """
    phones = [str(p) for p in (row.phones or []) if str(p).strip()]
    emails = [str(e) for e in (row.emails or []) if str(e).strip()]
    wa = (row.whatsapp_number or "").strip()
    return {
        "primary_phone": phones[0] if phones else "",
        "primary_phone_display": validation.phone_display(phones[0]) if phones else "",
        "extra_phones": phones[1:],
        "whatsapp_number": wa,
        "whatsapp_link_number": validation.whatsapp_number(wa),
        "email": emails[0] if emails else "",
        "extra_emails": emails[1:],
        "facebook_url": row.facebook_page_url or "",
        "office_address": row.office_address,
        "office_hours": row.office_hours,
        "whatsapp_message": row.whatsapp_default_message,
        "whatsapp_enabled": bool(row.whatsapp_enabled),
        "updated_at": S._dt(row.updated_at),
    }


def _settings_row(db: Session) -> SiteSetting:
    row = db.get(SiteSetting, 1)
    if row is None:  # the settings row is created by the migration/seed; absence is a 404
        raise HTTPException(status_code=404, detail="Site settings are not initialised")
    return row


@router.get("/settings/contact", response_model=ContactSettingsOut)
def admin_contact_settings(db: Session = Depends(get_db), user: User = Depends(require_role("ADMIN"))):
    """Exactly what the public website is publishing right now."""
    return contact_payload(_settings_row(db))


@router.put("/settings/contact", response_model=ContactSettingsOut)
def update_contact_settings(body: ContactSettingsIn, db: Session = Depends(get_db),
                            user: User = Depends(require_role("ADMIN"))):
    """Persist the four channels in one transaction and audit what actually changed.

    The API is the validation boundary, not the form: the same request can be made with curl.
    Extra entries already stored in the phone/email lists are kept behind the new primary one
    so an office with two numbers does not lose the second by editing the first.
    """
    row = _settings_row(db)
    before = contact_payload(row)

    old_phones = [str(p) for p in (row.phones or []) if str(p).strip()]
    old_emails = [str(e) for e in (row.emails or []) if str(e).strip()]
    extras = ([p for p in body.extra_phones if p != body.primary_phone]
              if body.extra_phones is not None
              else [p for p in old_phones if p != body.primary_phone])
    extra_mails = ([e for e in body.extra_emails if e != body.email]
                   if body.extra_emails is not None
                   else [e for e in old_emails if e != body.email])
    row.phones = [body.primary_phone] + extras
    row.emails = [body.email] + extra_mails
    row.whatsapp_number = body.whatsapp_number
    row.whatsapp_enabled = body.whatsapp_enabled
    row.facebook_page_url = body.facebook_url
    if body.office_address is not None:
        row.office_address = body.office_address
    if body.office_hours is not None:
        row.office_hours = body.office_hours
    if body.whatsapp_message is not None:
        row.whatsapp_default_message = body.whatsapp_message

    after = contact_payload(row)
    changed = {k: {"from": before.get(k), "to": after.get(k)}
               for k in ("primary_phone", "whatsapp_number", "email", "facebook_url")
               if before.get(k) != after.get(k)}
    db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="UPDATE_CONTACT_SETTINGS",
                    entity_type="site_settings", entity_id=1, detail={"changed": changed}))
    db.commit()
    db.refresh(row)
    return contact_payload(row)


@router.get("/settings")
def admin_settings(db: Session = Depends(get_db), user: User = Depends(require_role("ADMIN"))):
    return {c.name: getattr(_settings_row(db), c.name) for c in SiteSetting.__table__.columns}


SETTINGS_READ_ONLY = {"id", "created_at", "updated_at"}
# Values that end up in an href, a tel:/mailto: attribute or a rendered embed. They are
# scheme- and format-checked here because this endpoint is reachable with curl, not just
# through the form that happens to have a validation message.
SETTINGS_URL_FIELDS = {
    "facebook_page_url", "messenger_url", "instagram_url", "linkedin_url", "youtube_url",
    "tiktok_url", "x_url", "logo_url", "favicon_url", "default_og_image", "map_embed_url",
}


def _validate_settings_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise a generic settings payload, or reject it with a readable 422.

    Unknown or read-only keys are dropped rather than written: the old implementation set any
    attribute that happened to exist on the row, which is how ``javascript:`` reached an
    ``<a href>`` on every page. ``(field, reason)`` pairs are surfaced as the HTTP error.
    """
    columns = {c.name for c in SiteSetting.__table__.columns} - SETTINGS_READ_ONLY
    clean: Dict[str, Any] = {}
    problems: list[Dict[str, str]] = []
    for key, value in payload.items():
        if key not in columns:
            continue
        try:
            if key == "phones":
                clean[key] = validation.normalize_phone_list(value or [], field="Phone number")
            elif key == "emails":
                clean[key] = validation.normalize_email_list(value or [], field="Email address")
            elif key == "whatsapp_number":
                text = str(value or "").strip()
                clean[key] = validation.normalize_phone(text, field="WhatsApp number") if text else None
            elif key == "facebook_page_url":
                text = str(value or "").strip()
                clean[key] = validation.normalize_facebook_url(text) if text else None
            elif key == "site_url":
                # The canonical public origin is not just another URL field: it is published in
                # every canonical tag, Open Graph URL and JSON-LD block. It goes through the
                # shared origin policy, so a loopback or plain-http value cannot be introduced
                # in production even through a direct API call. Empty explicitly clears it.
                text = str(value or "").strip()
                clean[key] = (
                    require_public_origin(text, environment=settings.environment, field="Site URL")
                    if text
                    else ""
                )
            elif key in SETTINGS_URL_FIELDS:
                text = str(value or "").strip()
                clean[key] = (validation.normalize_https_url(text, field=key.replace("_", " "),
                                                             allow_http=key == "map_embed_url")
                              if text else None)
            else:
                clean[key] = value
        except ValueError as exc:
            problems.append({"field": key, "message": str(exc)})
    if problems:
        raise HTTPException(status_code=422, detail=problems)
    return clean


@router.put("/settings")
def update_settings(payload: Dict[str, Any], db: Session = Depends(get_db),
                    user: User = Depends(require_role("ADMIN"))):
    """Every editable setting in one write, validated and audited field by field."""
    row = _settings_row(db)
    clean = _validate_settings_payload(payload)
    changed = {k: {"from": getattr(row, k), "to": v}
               for k, v in clean.items() if getattr(row, k) != v}
    for k, v in clean.items():
        setattr(row, k, v)
    db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="UPDATE_SETTINGS",
                    entity_type="site_settings", entity_id=1,
                    detail={"fields": sorted(changed), "count": len(changed)}))
    db.commit()
    return {"ok": True, "changed": sorted(changed)}


# ------------------------------------------------------------------ generic CRUD
# Columns that must never appear in an API response. Keyed by model so that adding a resource
# to RESOURCES cannot silently leak a new secret: a model without an entry keeps every column.
SECRET_COLUMNS: Dict[Any, frozenset] = {
    User: frozenset({"password_hash", "mfa_secret", "mfa_recovery_codes",
                     "pending_email_token_hash"}),
}


def _model(resource: str):
    if resource not in RESOURCES:
        raise HTTPException(404, f"Unknown resource '{resource}'")
    return RESOURCES[resource]


def _row_to_dict(row) -> Dict[str, Any]:
    """Serialise one row for the back office, minus the columns that are secrets.

    ``users`` is the row type where this matters: ``password_hash`` is an offline-crackable
    credential, ``mfa_secret`` is the TOTP seed and ``mfa_recovery_codes`` are the single-use
    codes printed at enrolment. Together they are the whole account, so they never travel to a
    browser - not to an ADMIN and not to any other staff role that may read this endpoint. The
    fields stay write-only: passwords arrive through create/update and are stored as a hash.
    """
    hidden = SECRET_COLUMNS.get(type(row), frozenset())
    return {c.name: S._dt(getattr(row, c.name))
            for c in row.__table__.columns if c.name not in hidden}


@router.get("/resources")
def list_resources(user: User = Depends(require_staff)):
    return sorted(RESOURCES.keys())


@router.get("/{resource}")
def list_rows(resource: str, q: Optional[str] = None, page: int = 1, page_size: int = 25,
              order: Optional[str] = None, db: Session = Depends(get_db),
              user: User = Depends(require_staff)):
    model, _, searchable = _model(resource)
    stmt = select(model)
    if q and searchable:
        from sqlalchemy import or_
        stmt = stmt.where(or_(*[getattr(model, f).ilike(f"%{q}%") for f in searchable]))
    if order and hasattr(model, order.lstrip("-")):
        col = getattr(model, order.lstrip("-"))
        stmt = stmt.order_by(col.desc() if order.startswith("-") else col)
    elif hasattr(model, "id"):
        stmt = stmt.order_by(model.id.desc())
    rows = db.execute(stmt).scalars().all()
    total = len(rows)
    start = (page - 1) * page_size
    if read_audit.is_student_resource(resource):
        # One event per request. The query string, the page number and the result count are
        # deliberately not recorded: they are caller input and can carry a student's name.
        _audit_read(db, user, resource, "list")
    return {"total": total, "page": page, "page_size": page_size,
            "items": [_row_to_dict(r) for r in rows[start:start + page_size]]}


@router.get("/{resource}/{row_id}")
def get_row(resource: str, row_id: int, db: Session = Depends(get_db), user: User = Depends(require_staff)):
    model, _, _ = _model(resource)
    row = db.get(model, row_id)
    if not row:
        raise HTTPException(404, "Not found")
    if read_audit.is_student_resource(resource):
        _audit_read(db, user, resource, "detail", subject_id=row_id)
    return _row_to_dict(row)


def _audit_read(db: Session, user: User, resource: str, operation: str, *,
                subject_id: Optional[int] = None) -> None:
    """Record a staff read of student data, or refuse to serve it.

    Wrapped so every call site behaves identically: one event per request, and a 503 rather
    than an unaudited response if the record cannot be written.
    """
    try:
        read_audit.audit_student_read(db, user, resource=resource, operation=operation,
                                      subject_id=subject_id)
    except read_audit.AuditUnavailable:
        raise HTTPException(
            503, "This view is unavailable because the access could not be recorded."
        ) from None


def _assert_credential_authority(user: User, target: Optional[User] = None) -> None:
    """Setting a password through the generic form is an account-security action (Campaign 26).

    Measured defect: ``PUT /admin/users/{id}`` accepted a ``password`` from *any* staff session, so
    a COUNSELOR could replace an administrator's credential - and then sign in with it (an enrolled
    authenticator of the victim's, a locked account and the review gate were all that stood in the
    way, and none of them belongs to the caller). A password is either changed by the account holder
    or set by an operator who is already trusted with every account.

    So: ADMIN only, on this form, and the change is audited against the actor. The supported
    operator path stays ``python -m app.mgmt_admin --set-password``, which runs with database access
    and leaves a CLI audit entry.
    """
    if getattr(user, "role", None) != "ADMIN":
        raise HTTPException(
            403,
            "only an administrator can set a password on this form; an operator rotates a "
            "credential with `python -m app.mgmt_admin --set-password`",
        )
    if target is not None and target.id == user.id:
        raise HTTPException(
            400,
            "change your own password with `python -m app.mgmt_admin --set-password`, so the "
            "current credential is proved in a session that is not the one being changed",
        )


#: Account columns that decide what an account may *do* rather than what it contains.
ACCOUNT_AUTHORITY_COLUMNS = frozenset({"role", "is_active", "password", "password_hash"})

#: Account-security columns that only the security endpoints (and the CLI) may write.
#:
#: Measured defect (Campaign 26, WT2): ``PUT /admin/users/{id}`` accepted ``{"mfa_secret": "..."}``.
#: A second factor an account writes for itself, without ever proving a code from it, is not a second
#: factor - and writing one onto *another* account is a way to lock a reviewer out or to plant a
#: device the attacker controls. Enrolment has its own endpoints, which require a live code
#: (`/auth/mfa/enrol` then `/auth/mfa/enrol/confirm`); rotation has the CLI.
ACCOUNT_SECURITY_COLUMNS = frozenset({
    "mfa_secret", "mfa_confirmed_at", "mfa_recovery_codes", "mfa_last_used_step",
    "failed_login_count", "locked_until", "password_hash",
    # Email identity is a verified change (Campaign 40): these columns are written only by
    # app/services/identity.py. A form must never be able to stamp an address as verified, plant a
    # pending proposal, or rewrite the stored token hash.
    "email_verified_at", "pending_email", "pending_email_token_hash",
    "pending_email_expires_at", "pending_email_requested_at", "pending_email_requested_by",
})


def _blocked_columns(resource: str) -> frozenset:
    """Columns the generic CRUD form may not set for this resource."""
    blocked = set(TRUST_COLUMNS) | set(REVIEW_STATE_COLUMNS.get(resource, frozenset()))
    if resource == "users":
        blocked |= ACCOUNT_SECURITY_COLUMNS
    return frozenset(blocked)


def _assert_account_authority(resource: str, payload: Dict[str, Any], user: User,
                              target: Optional[User] = None) -> None:
    """Changing an account's powers is an administrator action (Campaign 26).

    Measured defect: ``PUT /admin/users/{id}`` accepted ``{"role": "ADMIN"}`` from the account itself,
    so a COUNSELOR could promote their own session to ADMIN - and ``POST /admin/users`` let them create
    an ADMIN outright. Both are privilege escalation through a data-entry form, and neither needs the
    victim's cooperation.

    The rule: rank is decided by an administrator about somebody else. An account may not raise or
    remove its own role or deactivate itself, and a non-administrator may not touch these columns at
    all. Everything else about a user row (name, phone, avatar) stays ordinary staff data entry.
    """
    if resource != "users":
        return
    touched = {field for field in payload if field in ACCOUNT_AUTHORITY_COLUMNS}
    if not touched:
        return
    if getattr(user, "role", None) != "ADMIN":
        raise HTTPException(
            403,
            "only an administrator can change an account's role, activity or credential: "
            + ", ".join(sorted(touched)),
        )
    if target is not None and target.id == user.id:
        raise HTTPException(
            400,
            "an account cannot change its own role or activity; another administrator must do it",
        )


def _refuse_direct_email_edit(resource: str, payload: Dict[str, Any]) -> None:
    """Email is a verified identity change, never a field on the user-edit form (Campaign 40).

    Before this, ``PUT /admin/users/{id}`` accepted ``{"email": "attacker@example.com"}`` and set the
    login identifier immediately - no proof the address belonged to the account, reachable by any
    staff role. All email changes now go through ``app/services/identity.py`` (pending + token), so
    the generic form refuses one outright and says where it moved to.
    """
    if resource == "users" and "email" in payload:
        raise HTTPException(
            409,
            "changing an account's email is a verified identity change; use "
            "POST /admin/identity/users/{id}/email-change (an administrator proposes the address, "
            "the new mailbox confirms a single-use token, then the email is replaced).",
        )


def _assert_trust_authority(resource: str, user: User) -> None:
    """Writing the verification register is a review action, not data entry."""
    if resource not in REVIEW_STATE_COLUMNS:
        return
    if ROLE_HIERARCHY.get(user.role, 0) < ROLE_HIERARCHY.get("DATA_MANAGER", 100):
        raise HTTPException(
            403, "verification records are written through the review workflow, not by this role")


def _assert_writable(resource: str) -> None:
    if resource in READ_ONLY_RESOURCES:
        raise HTTPException(405, f"'{resource}' is an immutable audit record and cannot be modified.")


def _assert_review_writable(resource: str) -> None:
    """Refuse generic edits and deletes of the verification register (F-2, F-4).

    Enforced in the service layer's only entry point for generic writes, so hiding a button in the
    back office is not the control - the API refuses the request whatever sent it.
    """
    if resource not in REVIEW_ONLY_RESOURCES:
        return
    raise HTTPException(
        405,
        f"'{resource}' is the verification register and is written through the review workflow: "
        "decide a field with POST /admin/verification/{id}/resolve, withdraw one with "
        "POST /admin/verification/{id}/withdraw, and record changes with "
        "POST /admin/verification/changes/{id}/decide. Rows are never deleted.",
    )


def _echoes_stored_value(row: Any, field: str, value: Any) -> bool:
    """Whether a payload value is simply the value already stored (a form echoing its fields)."""
    if not hasattr(row, field):
        return False
    stored = getattr(row, field)
    if stored is None and (value is None or str(value).strip() == ""):
        return True
    if stored is None or value is None:
        return False
    if not isinstance(stored, bool) and not isinstance(value, bool):
        try:
            return abs(float(stored) - float(value)) <= 1e-9
        except (TypeError, ValueError):
            pass
    return "".join(ch for ch in str(stored).lower() if ch.isalnum()) == \
        "".join(ch for ch in str(value).lower() if ch.isalnum())


def _refused_trust_writes(row: Any, payload: Dict[str, Any], blocked: frozenset) -> list[str]:
    """Blocked columns the caller is trying to *change*, rather than echo back (F-8).

    A back-office form submits every column it displays, including the trust columns, so refusing
    their mere presence would break every ordinary catalogue edit. Refusing a different value is
    the honest reading of "this is a review decision, not data entry": an echo changes nothing and
    an attempt is answered with 403 instead of a 200 that quietly did nothing.
    """
    return [f for f in payload if f in blocked and not _echoes_stored_value(row, f, payload[f])]


def _checked_password(password: Any) -> str:
    """Apply the staff-password policy before anything is hashed or stored.

    The generic CRUD form is not a validation boundary - anyone can POST here directly - so the
    policy is enforced on the way in. A rejected password is never stored: the 422 is raised
    before the row is built or the hash is replaced.
    """
    from app.core.passwords import password_policy_error

    error = password_policy_error(password)
    if error:
        raise HTTPException(422, error)
    return str(password)


def _client_value_error(exc: Exception) -> bool:
    """Whether a database error is the client's value rather than our fault (F-6, C2-11).

    ``DataError`` is PostgreSQL rejecting a parameter it cannot read as the column's type
    (``'not-a-number'`` for a numeric column, ``'twelve'`` for an integer): SQLSTATE class ``22``,
    "data exception". ``StatementError`` is SQLAlchemy refusing to *bind* a Python value that a
    column cannot hold at all (a mapping, a list): also the caller's data.

    ``ProgrammingError`` covers two different things and they are told apart by SQLSTATE. Raised
    client-side when the driver cannot *adapt* the Python object it was handed (``{"a": 1}`` for
    a numeric column) it carries no SQLSTATE at all. Raised by the server as ``42804`` it means the
    parameter's type does not match the column (``true`` for a numeric column), which is again the
    caller's value. Anything else in ``ProgrammingError`` — a bad statement, a missing relation —
    is our bug and keeps propagating.

    Deliberately not a catch-all. An operational error (the database went away) and an integrity
    error (duplicate key, dangling reference) are defects or conflicts, not mistyped input, and
    answering 422 for them would hide exactly the failures worth seeing.
    """
    if isinstance(exc, (DataError, OverflowError)):
        # ``OverflowError`` is the driver refusing a number that does not fit the column it was
        # aimed at (``10 ** 400`` into ``bigint``): the value, not the statement.
        return True
    if isinstance(exc, ProgrammingError):
        orig = getattr(exc, "orig", None)
        sqlstate = getattr(orig, "sqlstate", "missing")
        return sqlstate is None or str(sqlstate).startswith("42804")
    if isinstance(exc, StatementError):
        orig = getattr(exc, "orig", None)
        # A bind failure carries the offending Python value; there is no other class of statement
        # error that means "this input cannot be stored".
        if orig is None:
            return True
        if isinstance(orig, (DataError, ValueError, TypeError, OverflowError)):
            return True
        return (isinstance(orig, ProgrammingError)
                and str(getattr(orig, "sqlstate", "missing")).startswith("42804"))
    return False


def _reject_unrepresentable(payload: Dict[str, Any], model: Any = None) -> None:
    """Refuse values that could be stored but never served (C2-11).

    ``NaN`` and ``Infinity`` are not JSON: a client can send them (Python's ``json`` accepts the
    literals, and a string like ``"NaN"`` is read by the numeric column just as happily),
    PostgreSQL's ``double precision`` accepts them, and the value is then stored — after which
    *every* response that serialises the row fails, because the writer refuses to emit them. One
    request would leave a record the API can never return. Refusing them before the write is the
    only outcome that neither stores nonsense nor hides it.

    Checked in three places because there are three ways to arrive: a native float in the payload,
    a non-finite *string* aimed at a numeric column, and either of those nested inside a JSON
    column, where it breaks serialisation just the same.
    """

    def _walk(value: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(value, float) and not math.isfinite(value):
            raise HTTPException(
                422,
                "one or more values are not valid for their field (JSON has no NaN or Infinity); "
                "nothing was saved.",
            )
        if isinstance(value, dict):
            for item in value.values():
                _walk(item, depth + 1)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                _walk(item, depth + 1)

    _walk(payload or {})

    if model is None or not isinstance(payload, dict):
        return
    columns = getattr(getattr(model, "__table__", None), "columns", None)
    if columns is None:
        return
    for field, value in payload.items():
        if field not in columns:
            continue
        column_type = columns[field].type
        if not isinstance(column_type, (JSON, ARRAY)) and isinstance(value, (dict, list, tuple, set)):
            # A mapping or a sequence aimed at a scalar column is not a value the field can hold;
            # the driver would otherwise turn it into its own literal (``["USD"]`` was stored as
            # the text ``{USD}``), silently writing something nobody asked for.
            raise HTTPException(
                422,
                f"'{field}' takes a single value, not a list or object; nothing was saved.",
            )
        if isinstance(value, str):
            if not isinstance(column_type, (Float, Numeric, Integer, BigInteger, SmallInteger)):
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(number):
                raise HTTPException(
                    422,
                    "one or more values are not valid for their field (not a finite number); "
                    "nothing was saved.",
                )
        if isinstance(value, bool):
            if isinstance(column_type, (Integer, BigInteger, SmallInteger, Float, Numeric)):
                raise HTTPException(
                    422,
                    f"'{field}' takes a number, not true/false; nothing was saved.",
                )
            continue
        if isinstance(value, float) and isinstance(column_type, (Integer, BigInteger, SmallInteger)):
            if not value.is_integer():
                # PostgreSQL rounds when it casts, so 1.5 would be stored as 2 - a value the
                # caller never sent.
                raise HTTPException(
                    422,
                    f"'{field}' takes a whole number; nothing was saved.",
                )


def _refuse_client_values(db: Session, resource: str, operation: Callable[[], _T]) -> _T:
    """Run a write, answering 422 when the database refuses a value's type (C2-11).

    The generic CRUD form is not a validation boundary and never was, so a wrong-typed value gets
    as far as the column. What matters is the answer: PostgreSQL's ``DataError`` means "this value
    cannot be stored in this field", which is a client error, and it used to surface as a 500
    whenever the refusal happened at a ``flush()`` inside the write rather than at the commit that
    followed it. Nothing was persisted either way - the transaction rolls back - so only the
    answer was wrong.

    Everything else propagates unchanged (see :func:`_client_value_error`).
    """
    try:
        return operation()
    except (DataError, ProgrammingError, StatementError, OverflowError) as exc:
        if not _client_value_error(exc):
            raise
        db.rollback()
        log.info("generic CRUD refused a value the column type cannot hold (%s, resource=%s)",
                 type(exc).__name__, resource)
        raise HTTPException(
            422,
            "one or more values are not valid for their field (wrong type or out of range); "
            "nothing was saved.",
        ) from None


@router.post("/{resource}")
def create_row(resource: str, payload: Dict[str, Any], db: Session = Depends(get_db),
               user: User = Depends(require_staff)):
    model, slug_field, _ = _model(resource)
    _assert_trust_authority(resource, user)
    _reject_unrepresentable(payload, model)
    blocked = _blocked_columns(resource)
    data = {k: v for k, v in payload.items()
            if hasattr(model, k) and k != "id" and k not in blocked}
    if slug_field and not data.get("slug") and data.get(slug_field):
        data["slug"] = slugify(str(data[slug_field]))
    _assert_account_authority(resource, payload, user)
    if model is User and payload.get("password"):
        from app.core.security import hash_password
        _assert_credential_authority(user)
        data.pop("password", None)
        data["password_hash"] = hash_password(_checked_password(payload["password"]))
    row = model(**data)
    db.add(row)
    db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="CREATE", entity_type=resource))
    if resource in REVIEW_ONLY_RESOURCES and getattr(row, "entity_type", None) \
            and getattr(row, "entity_id", None):
        # C2-12: a new claim is a register mutation, so the entity is re-derived from the register
        # in this same transaction rather than left describing the register as it was before the
        # insert. A row created here is always NEEDS_REVIEW (status is a trust column and cannot be
        # set through this form), so the only possible effect is to *lower* trust: this can never
        # certify a record, and it never stamps the creating account as the verifier.
        #
        # The flush is not optional. Sessions are created with ``autoflush=False``, so without it
        # the derivation would read the register as it was *before* this row - decide VERIFIED -
        # and write that stale answer onto the entity. Flushed through the same guard as every other
        # write here, so a wrong-typed value in the payload is still answered with 422.
        _refuse_client_values(db, resource, db.flush)
        review.refresh_entity_state(db, row.entity_type, row.entity_id, user.email)
    _commit_or_refuse(db, resource)
    db.refresh(row)
    return _row_to_dict(row)


@router.put("/{resource}/{row_id}")
def update_row(resource: str, row_id: int, payload: Dict[str, Any], db: Session = Depends(get_db),
               user: User = Depends(require_staff)):
    _assert_writable(resource)
    model, _, _ = _model(resource)
    row = db.get(model, row_id)
    if not row:
        raise HTTPException(404, "Not found")
    _assert_account_authority(resource, payload, user, target=row)
    _refuse_direct_email_edit(resource, payload)
    if model is User and payload.get("password"):
        from app.core.security import hash_password
        _assert_credential_authority(user, row)
        row.password_hash = hash_password(_checked_password(payload.pop("password")))
        # A credential change is security-relevant on its own, so it is recorded even when the rest
        # of the payload changes nothing and the generic UPDATE entry is not written.
        db.add(AuditLog(actor_id=user.id, actor_email=user.email,
                        action="USER_PASSWORD_SET_BY_FORM", entity_type="users",
                        entity_id=row.id, detail={"target_email": row.email,
                                                  "target_role": row.role}))
    _assert_trust_authority(resource, user)
    _assert_review_writable(resource)
    blocked = _blocked_columns(resource)
    refused = _refused_trust_writes(row, payload, blocked)
    if refused:
        raise HTTPException(
            403,
            "these columns are recorded by the review workflow, not by this form: "
            + ", ".join(sorted(refused)),
        )
    # Shape validation after the authority checks: a write refused for who may make it is still
    # reported as 403/405, not re-labelled as a bad value.
    _reject_unrepresentable(payload, model)
    detail: Dict[str, Any] = {"fields": list(payload)}
    if catalogue_writes.governs(model):
        # A catalogue record carries a verification claim, and this generic form is not the review
        # workflow. One function applies the values *and* invalidates a verification the edit no
        # longer supports, in this request's single transaction: confidence becomes NEEDS_REVIEW,
        # the reviewer and dates are cleared, the edited field is re-registered as a claim
        # awaiting review, and a CatalogueChange keeps the previous value beside the new one.
        # See app/services/catalogue_writes.py for why that is the importer's rule, not a new one.
        #
        # C2-11: this path flushes inside the service (the value, then the trust columns), so a
        # value PostgreSQL cannot store is refused there and used to escape as a 500. The flush is
        # part of this one write, so the refusal is mapped here, before the commit.
        edit = _refuse_client_values(db, resource, lambda: catalogue_writes.apply_direct_edit(
            db, model=model, row=row, payload=payload, actor=user.email, blocked=blocked))
        detail["invalidated_verification"] = edit["invalidated"]
        if edit["invalidated"]:
            # Field names and the previous state only - never the values, which may be student-
            # facing content and do not belong in an audit line.
            detail["material_fields"] = edit["material_fields"]
            detail["previous_confidence"] = edit["previous_confidence"]
    else:
        for k, v in payload.items():
            if hasattr(row, k) and k not in ("id", "created_at") and k not in blocked:
                setattr(row, k, v)
    db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="UPDATE",
                    entity_type=resource, entity_id=row_id, detail=detail))
    _commit_or_refuse(db, resource)
    db.refresh(row)
    return _row_to_dict(row)


def _commit_or_refuse(db: Session, resource: str) -> None:
    """Commit a generic write, or answer 422 when the database refuses a value's type (F-6).

    This form is not a validation boundary and never was: ``{"tuition_annual": "not-a-number"}``
    reached the column and PostgreSQL raised, which surfaced as a 500. Nothing was ever persisted -
    the transaction rolls back - so the state was already safe and only the answer was wrong: a
    client error reported as a server fault, which hides real faults among mistyped ones.

    Deliberately narrow. Only the two type/parameter errors are translated; a constraint failure
    (duplicate key, dangling reference) keeps its own behaviour, because calling that "invalid
    input" would hide a defect we actually want to see.
    """
    try:
        db.commit()
    except (DataError, ProgrammingError, StatementError, OverflowError) as exc:
        if not _client_value_error(exc):
            raise
        db.rollback()
        log.info("generic CRUD refused a value the column type cannot hold (%s, resource=%s)",
                 type(exc).__name__, resource)
        raise HTTPException(
            422,
            "one or more values are not valid for their field (wrong type or out of range); "
            "nothing was saved.",
        ) from None


# Columns that point at a staff user. When that user is deleted the row they are attached to
# must survive: an application, a lead or an audit entry is a business record that outlives
# whoever happened to be handling it. Every one of these columns is nullable, so the delete
# detaches rather than cascades.
#
# audit_logs is the one that matters most. It also stores `actor_email`, so clearing actor_id
# keeps the trail readable ("who did this") while removing the foreign key - which is what lets
# the audit log stay immutable and still allow staff offboarding. Never add audit_logs to a
# cascade: erasing a departing employee's actions is exactly what an audit log exists to prevent.
_USER_REFERENCES: tuple[tuple[str, str], ...] = (
    ("audit_logs", "actor_id"),
    ("applications", "counselor_id"),
    ("application_status_history", "changed_by"),
    ("appointments", "counselor_id"),
    ("leads", "assigned_to"),
    ("notifications", "user_id"),
    ("student_profiles", "user_id"),
    ("whatsapp_conversations", "assigned_to"),
)


def _detach_user_references(db: Session, user_id: int) -> dict[str, int]:
    """Null out every FK pointing at this user. Returns {table: rows_detached}."""
    detached: dict[str, int] = {}
    for table, column in _USER_REFERENCES:
        result = db.execute(
            text(f"UPDATE {table} SET {column} = NULL WHERE {column} = :uid"), {"uid": user_id}
        )
        # ``execute`` returns CursorResult for DML; getattr keeps this honest across drivers
        # (and across SQLAlchemy versions where the static return type is the base Result).
        rowcount = getattr(result, "rowcount", 0)
        if rowcount:
            detached[table] = int(rowcount)
    return detached


@router.delete("/{resource}/{row_id}")
def delete_row(resource: str, row_id: int, db: Session = Depends(get_db),
               user: User = Depends(require_role("SENIOR_COUNSELOR"))):
    _assert_writable(resource)
    _assert_review_writable(resource)
    model, _, _ = _model(resource)
    row = db.get(model, row_id)
    if not row:
        raise HTTPException(404, "Not found")

    # A student profile is the root of an ownership tree with eight dependent tables, uploaded
    # documents in object storage and server-owned assistant sessions. A bare row delete can only
    # fail, so it is routed through the transactional eraser, which revokes sessions first and
    # removes the dependents leaf-first in one transaction.
    if model is StudentProfile:
        try:
            counts = erasure.erase_student_profile(
                db, row_id, actor_id=user.id, actor_email=user.email)
        except erasure.ProfileNotFound:
            raise HTTPException(404, "Not found") from None
        except erasure.ErasureConflict:
            # An expected data conflict: the eraser rolled back, nothing changed, and the client
            # can act on it. Distinct from a defect in our own code.
            raise HTTPException(
                409, "This profile still has records that block erasure; nothing was changed."
            ) from None
        except Exception:
            # Unexpected, and by construction pre-commit: the eraser no longer lets a failure in
            # the post-commit object deletion escape (it reports that as unconfirmed work below).
            # So the transaction is genuinely rolled back when we reach here.
            log.exception("student-profile erasure failed unexpectedly for id=%s", row_id)
            raise HTTPException(
                500, "The profile could not be erased and nothing was changed."
            ) from None
        body = {"ok": True, "erased": counts}
        if counts.get("storage_unconfirmed"):
            # The database erasure committed but file deletion could not be confirmed. Never
            # dress this up as a rollback: the records are gone and the caller must know that.
            body["complete"] = False
            body["objects_pending"] = counts.get("objects_pending", 0)
            body["detail"] = (
                "Student records were erased; some file deletions remain pending and will be "
                "retried."
            )
        elif counts.get("objects_pending"):
            # Be explicit rather than claiming a complete erasure: the database records are gone,
            # but some stored files are still queued and will be retried.
            body["complete"] = False
            body["objects_pending"] = counts["objects_pending"]
        else:
            body["complete"] = True
        return body

    detail: dict = {}
    if model is User:
        if row.id == user.id:
            raise HTTPException(400, "You cannot delete your own account.")
        detail["detached"] = _detach_user_references(db, row.id)

    db.delete(row)
    db.add(AuditLog(actor_id=user.id, actor_email=user.email, action="DELETE",
                    entity_type=resource, entity_id=row_id, detail=detail))
    db.commit()
    return {"ok": True}

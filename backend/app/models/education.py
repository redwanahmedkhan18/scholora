"""Education intelligence graph: Country -> University -> Faculty -> Department -> Program -> Requirements."""
import re
from datetime import date
from typing import List, Optional

from sqlalchemy import (
    Date,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import JSONType, SeoMixin, TimestampMixin, VerificationMixin

#: A destination is either a sovereign country (ISO 3166-1 alpha-2 code, ``iso_code='GB'``)
#: or a study region inside one (ISO 3166-2 subdivision code, ``iso_code='GB-SCT'``). Regions
#: exist so Scotland can be listed and filtered on its own without pretending to be a country
#: with its own visa regime, currency and ISO 3166-1 code.
DESTINATION_KINDS = ["COUNTRY", "REGION"]

#: ISO 3166-1 alpha-2 for a sovereign country; ISO 3166-2 subdivision for a region.
_COUNTRY_CODE_RE = re.compile(r"^[A-Z]{2}$")
_REGION_CODE_RE = re.compile(r"^[A-Z]{2}-[A-Z0-9]{1,3}$")


def destination_code_error(kind: str, code: str) -> Optional[str]:
    """Return why an ISO code is invalid for this destination kind, or ``None``.

    The shape matters: ``GB`` is a sovereign ISO 3166-1 code, ``GB-SCT`` is an ISO 3166-2
    subdivision and must never be treated as a country. Validation lives here so the model,
    the admin form and the importer all apply exactly the same rule.
    """
    kind = (kind or "COUNTRY").upper()
    value = (code or "").strip().upper()
    if not value:
        return None
    if kind == "REGION":
        if not _REGION_CODE_RE.match(value):
            return (f"region iso_code {code!r} must be an ISO 3166-2 subdivision such as "
                    f"'GB-SCT' (two letters, a hyphen, then up to three letters/digits)")
    elif not _COUNTRY_CODE_RE.match(value):
        if _REGION_CODE_RE.match(value):
            return (f"country iso_code {code!r} looks like an ISO 3166-2 subdivision code; a "
                    f"sovereign destination needs an ISO 3166-1 alpha-2 code such as 'GB' "
                    f"(make the row kind='REGION' if it really is a subdivision)")
        return (f"country iso_code {code!r} must be an ISO 3166-1 alpha-2 code such as 'GB' "
                f"or 'JP', not a subdivision or name")
    return None


class Country(Base, TimestampMixin, SeoMixin):
    __tablename__ = "countries"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    slug: Mapped[str] = mapped_column(String(140), unique=True, index=True)
    iso2: Mapped[Optional[str]] = mapped_column(String(2))
    # Sovereign code for a COUNTRY (`GB`), subdivision code for a REGION (`GB-SCT`). Unique,
    # so a destination can never be inserted twice; that is what keeps the approved list
    # duplicate-free (South Korea and Germany each appear exactly once).
    iso_code: Mapped[Optional[str]] = mapped_column(String(8), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="COUNTRY", index=True)
    parent_country_id: Mapped[Optional[int]] = mapped_column(ForeignKey("countries.id"), index=True)
    #: False marks a row that exists for grouping/SEO only and must not be offered as a place
    #: to study. Defaults to True, which is the meaning every existing row already had.
    is_study_destination: Mapped[bool] = mapped_column(default=True)
    flag_emoji: Mapped[Optional[str]] = mapped_column(String(16))
    region: Mapped[Optional[str]] = mapped_column(String(80))
    tagline: Mapped[Optional[str]] = mapped_column(String(255))
    summary: Mapped[Optional[str]] = mapped_column(Text)
    hero_image: Mapped[Optional[str]] = mapped_column(String(600))
    card_image: Mapped[Optional[str]] = mapped_column(String(600))
    accent_color: Mapped[Optional[str]] = mapped_column(String(32), default="#1d4ed8")
    why_study: Mapped[List[str]] = mapped_column(JSONType, default=list)
    popular_subjects: Mapped[List[str]] = mapped_column(JSONType, default=list)
    intakes: Mapped[List[str]] = mapped_column(JSONType, default=list)
    currency: Mapped[Optional[str]] = mapped_column(String(8), default="USD")
    tuition_min: Mapped[Optional[float]] = mapped_column(Float)
    tuition_max: Mapped[Optional[float]] = mapped_column(Float)
    living_cost_min: Mapped[Optional[float]] = mapped_column(Float)
    living_cost_max: Mapped[Optional[float]] = mapped_column(Float)
    visa_summary: Mapped[Optional[str]] = mapped_column(Text)
    visa_resources: Mapped[List[dict]] = mapped_column(JSONType, default=list)
    work_rights: Mapped[Optional[str]] = mapped_column(Text)
    post_study_work: Mapped[Optional[str]] = mapped_column(Text)
    student_life: Mapped[Optional[str]] = mapped_column(Text)
    faqs: Mapped[List[dict]] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")   # §53
    is_featured: Mapped[bool] = mapped_column(default=False)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    application_available: Mapped[bool] = mapped_column(default=True)

    universities: Mapped[List["University"]] = relationship(
        back_populates="country", foreign_keys="University.country_id",
    )
    #: Regions (e.g. Scotland) inside this country. A sovereign country has none of its own
    #: universities in a region - the region row holds them, and country-wide queries include
    #: its children's institutions.
    regions: Mapped[List["Country"]] = relationship(
        back_populates="parent", cascade="save-update, merge",
    )
    parent: Mapped[Optional["Country"]] = relationship(
        back_populates="regions", remote_side=[id],
    )


def validate_country_hierarchy(country: "Country") -> None:
    """Reject a destination row that would misrepresent geography.

    Called before every insert and update, so it covers the seed, the admin CRUD endpoints,
    the importer and the tests alike. A region must name its sovereign parent and carry a
    subdivision code; a sovereign country must not claim a parent.
    """
    kind = (country.kind or "COUNTRY").upper()
    if kind not in DESTINATION_KINDS:
        raise ValueError(f"country.kind must be one of {DESTINATION_KINDS}, not {country.kind!r}")
    code = (country.iso_code or "").upper().strip() or None
    if country.iso2 is not None and not _COUNTRY_CODE_RE.match((country.iso2 or "").upper()):
        raise ValueError(f"iso2 must be a two-letter ISO 3166-1 code, not {country.iso2!r}")
    if kind == "REGION" and country.iso2:
        raise ValueError(
            f"region {country.name!r} must not carry iso2; use the subdivision iso_code only"
        )
    if code:
        code_error = destination_code_error(kind, code)
        if code_error:
            raise ValueError(code_error)
    if kind == "REGION":
        if not country.parent_country_id:
            raise ValueError(
                f"region {country.name!r} needs parent_country_id (a region is inside a country)"
            )
        if not code:
            raise ValueError(
                f"region {country.name!r} needs a subdivision iso_code such as 'GB-SCT', not {country.iso_code!r}"
            )
    else:
        if country.parent_country_id:
            raise ValueError(
                f"sovereign country {country.name!r} cannot have parent_country_id; "
                "model it as kind='REGION' instead"
            )
    if code is None and country.iso2:
        country.iso_code = country.iso2.upper()


@event.listens_for(Country, "before_insert")
@event.listens_for(Country, "before_update")
def _validate_country(mapper, connection, target: Country) -> None:  # noqa: ARG001
    validate_country_hierarchy(target)
    if (target.kind or "COUNTRY") == "REGION" and target.parent_country_id:
        parent = connection.execute(
            select(Country.kind).where(Country.id == target.parent_country_id)
        ).first()
        if parent is None:
            raise ValueError(f"region {target.name!r} names an unknown parent country")
        if (parent[0] or "COUNTRY") != "COUNTRY":
            raise ValueError(
                f"region {target.name!r} must belong to a sovereign COUNTRY, not another region"
            )


class City(Base, TimestampMixin):
    __tablename__ = "cities"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(140), index=True)
    country_id: Mapped[int] = mapped_column(ForeignKey("countries.id"))


class University(Base, TimestampMixin, SeoMixin, VerificationMixin):
    __tablename__ = "universities"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    slug: Mapped[str] = mapped_column(String(280), unique=True, index=True)
    country_id: Mapped[int] = mapped_column(ForeignKey("countries.id"), index=True)
    #: Optional study region *inside* the sovereign country (e.g. Scotland inside the United
    #: Kingdom). Ownership stays with ``country_id`` so a country-wide query keeps returning
    #: these institutions; the region link is what lets a region page filter to its own.
    region_id: Mapped[Optional[int]] = mapped_column(ForeignKey("countries.id"), index=True)
    city: Mapped[Optional[str]] = mapped_column(String(120))
    campus: Mapped[Optional[str]] = mapped_column(String(255))
    logo_url: Mapped[Optional[str]] = mapped_column(String(600))
    hero_image: Mapped[Optional[str]] = mapped_column(String(600))
    institution_type: Mapped[Optional[str]] = mapped_column(String(40), default="PUBLIC")
    established_year: Mapped[Optional[int]] = mapped_column(Integer)
    website: Mapped[Optional[str]] = mapped_column(String(600))
    international_website: Mapped[Optional[str]] = mapped_column(String(600))
    application_portal: Mapped[Optional[str]] = mapped_column(String(600))
    overview: Mapped[Optional[str]] = mapped_column(Text)
    accreditation: Mapped[Optional[str]] = mapped_column(Text)
    student_count: Mapped[Optional[int]] = mapped_column(Integer)
    international_students: Mapped[Optional[int]] = mapped_column(Integer)
    student_life: Mapped[Optional[str]] = mapped_column(Text)
    accommodation: Mapped[Optional[str]] = mapped_column(Text)
    faqs: Mapped[List[dict]] = mapped_column(JSONType, default=list)
    partner_status: Mapped[str] = mapped_column(String(30), default="NON_PARTNER")  # §54 (internal)
    is_featured: Mapped[bool] = mapped_column(default=False)
    is_published: Mapped[bool] = mapped_column(default=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)

    country: Mapped[Country] = relationship(back_populates="universities", foreign_keys=[country_id])
    region: Mapped[Optional[Country]] = relationship(foreign_keys=[region_id])
    rankings: Mapped[List["UniversityRanking"]] = relationship(back_populates="university", cascade="all, delete-orphan")
    programs: Mapped[List["Program"]] = relationship(back_populates="university", cascade="all, delete-orphan")
    departments: Mapped[List["Department"]] = relationship(back_populates="university", cascade="all, delete-orphan")
    faculties: Mapped[List["Faculty"]] = relationship(back_populates="university",
                                                      cascade="all, delete-orphan",
                                                      order_by="Faculty.position")
    professors: Mapped[List["Professor"]] = relationship(back_populates="university", cascade="all, delete-orphan")
    partnership: Mapped[Optional["UniversityPartnership"]] = relationship(
        back_populates="university", uselist=False, cascade="all, delete-orphan")
    aliases: Mapped[List["UniversityAlias"]] = relationship(
        back_populates="university", cascade="all, delete-orphan",
        order_by="UniversityAlias.name")


class UniversityAlias(Base, TimestampMixin):
    """Another name an institution is known by, without creating a second institution.

    Institutions rename and merge ("Tokyo Institute of Technology" became part of "Institute of
    Science Tokyo"; "Ryerson University" became "Toronto Metropolitan University"). A student who
    types the former name must reach the current record, and the catalogue must never hold two
    institutions for one campus. The alias is therefore a *name for* a university, carrying its own
    source so the rename itself is provenance, not folklore (Campaign 24).
    """

    __tablename__ = "university_aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    university_id: Mapped[int] = mapped_column(
        ForeignKey("universities.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    #: Casefolded, whitespace-collapsed form. Unique across the table, because one name cannot
    #: identify two institutions - that constraint is what stops a duplicate being created.
    name_normalized: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    #: FORMER_NAME, LEGAL_NAME, ABBREVIATION or ALIAS.
    kind: Mapped[str] = mapped_column(String(20), default="ALIAS")
    source_url: Mapped[Optional[str]] = mapped_column(String(600))
    is_active: Mapped[bool] = mapped_column(default=True)

    university: Mapped["University"] = relationship(back_populates="aliases")


@event.listens_for(University, "before_insert")
@event.listens_for(University, "before_update")
def _validate_university_region(mapper, connection, target: University) -> None:  # noqa: ARG001
    """A region must actually sit inside the university's country.

    Without this a Glasgow record could be tagged as a region of Germany and a "Scotland"
    filter would return a German institution - the exact false fact this model exists to stop.
    """
    if not target.region_id:
        return
    region = connection.execute(
        select(Country.kind, Country.parent_country_id).where(Country.id == target.region_id)
    ).first()
    if region is None:
        raise ValueError(f"unknown region_id {target.region_id}")
    kind, parent_id = region
    if (kind or "COUNTRY") != "REGION":
        raise ValueError(
            "universities.region_id must reference a REGION row, not a sovereign country"
        )
    if parent_id != target.country_id:
        raise ValueError(
            "universities.region_id must be a region of universities.country_id "
            f"(region parent {parent_id}, country {target.country_id})"
        )


class UniversityRanking(Base, TimestampMixin, VerificationMixin):
    """§16 - never store a bare 'World Rank #200'."""
    __tablename__ = "university_rankings"
    id: Mapped[int] = mapped_column(primary_key=True)
    university_id: Mapped[int] = mapped_column(ForeignKey("universities.id"), index=True)
    provider: Mapped[str] = mapped_column(String(120))          # QS / THE / ARWU / US News
    edition_year: Mapped[int] = mapped_column(Integer)
    rank_overall: Mapped[Optional[str]] = mapped_column(String(40))
    rank_national: Mapped[Optional[str]] = mapped_column(String(40))
    rank_regional: Mapped[Optional[str]] = mapped_column(String(40))
    subject: Mapped[Optional[str]] = mapped_column(String(160))
    rank_subject: Mapped[Optional[str]] = mapped_column(String(40))
    university: Mapped[University] = relationship(back_populates="rankings")


class UniversityPartnership(Base, TimestampMixin):
    """§54 - commercial data, never exposed on public endpoints."""
    __tablename__ = "university_partnerships"
    id: Mapped[int] = mapped_column(primary_key=True)
    university_id: Mapped[int] = mapped_column(ForeignKey("universities.id"), unique=True)
    status: Mapped[str] = mapped_column(String(30), default="NON_PARTNER")
    representative: Mapped[Optional[str]] = mapped_column(String(160))
    contact_email: Mapped[Optional[str]] = mapped_column(String(200))
    contact_phone: Mapped[Optional[str]] = mapped_column(String(60))
    region: Mapped[Optional[str]] = mapped_column(String(120))
    commission_notes: Mapped[Optional[str]] = mapped_column(Text)
    agreement_reference: Mapped[Optional[str]] = mapped_column(String(160))
    agreement_expiry: Mapped[Optional[date]] = mapped_column(Date)
    university: Mapped[University] = relationship(back_populates="partnership")


class Faculty(Base, TimestampMixin, SeoMixin, VerificationMixin):
    """
    An academic division inside a university: Faculty of Engineering, Business School,
    College of Arts, Institute of Public Health.

    The specification asks for a four-level hierarchy - University > Faculty/School >
    Department > Programme - and this is the level that used to be missing. It lived as
    `departments.faculty_school`, a free-text String(200), which meant the same division was
    retyped once per department with no dean, no website and no provenance, and no way to
    show a division page or catch two spellings of the same school.

    Not to be confused with `Professor`, which the public API exposes under /faculty/{slug}
    in the academic-staff sense. Divisions are addressed under /faculties/*.
    """
    __tablename__ = "faculties"
    id: Mapped[int] = mapped_column(primary_key=True)
    university_id: Mapped[int] = mapped_column(ForeignKey("universities.id"), index=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    slug: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    # Faculty / School / College / Institute - universities genuinely use all four, and the
    # word is part of the name, so this is for grouping and filtering rather than display.
    kind: Mapped[str] = mapped_column(String(40), default="FACULTY", index=True)
    dean_name: Mapped[Optional[str]] = mapped_column(String(200))
    dean_title: Mapped[Optional[str]] = mapped_column(String(120))
    website: Mapped[Optional[str]] = mapped_column(String(600))
    email: Mapped[Optional[str]] = mapped_column(String(255))
    overview: Mapped[Optional[str]] = mapped_column(Text)
    research_areas: Mapped[List[str]] = mapped_column(JSONType, default=list)
    position: Mapped[int] = mapped_column(Integer, default=0)
    university: Mapped[University] = relationship(back_populates="faculties")
    departments: Mapped[List["Department"]] = relationship(
        back_populates="faculty", order_by="Department.name")

    __table_args__ = (UniqueConstraint("university_id", "name", name="uq_faculty_university_name"),)


class Department(Base, TimestampMixin):
    __tablename__ = "departments"
    id: Mapped[int] = mapped_column(primary_key=True)
    university_id: Mapped[int] = mapped_column(ForeignKey("universities.id"), index=True)
    faculty_id: Mapped[Optional[int]] = mapped_column(ForeignKey("faculties.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(240), index=True)
    website: Mapped[Optional[str]] = mapped_column(String(600))
    overview: Mapped[Optional[str]] = mapped_column(Text)
    research_areas: Mapped[List[str]] = mapped_column(JSONType, default=list)
    university: Mapped[University] = relationship(back_populates="departments")
    faculty: Mapped[Optional["Faculty"]] = relationship(back_populates="departments")


class Program(Base, TimestampMixin, SeoMixin, VerificationMixin):
    __tablename__ = "programs"
    id: Mapped[int] = mapped_column(primary_key=True)
    university_id: Mapped[int] = mapped_column(ForeignKey("universities.id"), index=True)
    department_id: Mapped[Optional[int]] = mapped_column(ForeignKey("departments.id"), index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    slug: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    degree_level: Mapped[str] = mapped_column(String(20), index=True)
    award: Mapped[Optional[str]] = mapped_column(String(80))            # MSc, BSc, PhD
    discipline: Mapped[Optional[str]] = mapped_column(String(160), index=True)
    subject_tags: Mapped[List[str]] = mapped_column(JSONType, default=list)
    specializations: Mapped[List[str]] = mapped_column(JSONType, default=list)
    overview: Mapped[Optional[str]] = mapped_column(Text)
    duration_months: Mapped[Optional[int]] = mapped_column(Integer)
    credits: Mapped[Optional[int]] = mapped_column(Integer)
    study_mode: Mapped[Optional[str]] = mapped_column(String(60), default="Full-time")
    language: Mapped[Optional[str]] = mapped_column(String(60), default="English")
    campus: Mapped[Optional[str]] = mapped_column(String(160))
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    tuition_annual: Mapped[Optional[float]] = mapped_column(Float)
    tuition_total: Mapped[Optional[float]] = mapped_column(Float)
    tuition_per_credit: Mapped[Optional[float]] = mapped_column(Float)
    application_fee: Mapped[Optional[float]] = mapped_column(Float)
    deposit: Mapped[Optional[float]] = mapped_column(Float)
    insurance_annual: Mapped[Optional[float]] = mapped_column(Float)
    other_fees: Mapped[List[dict]] = mapped_column(JSONType, default=list)
    living_cost_annual: Mapped[Optional[float]] = mapped_column(Float)
    scholarship_available: Mapped[bool] = mapped_column(default=False)
    career_outcomes: Mapped[Optional[str]] = mapped_column(Text)
    application_procedure: Mapped[List[str]] = mapped_column(JSONType, default=list)
    research_areas: Mapped[List[str]] = mapped_column(JSONType, default=list)   # PhD programs
    is_featured: Mapped[bool] = mapped_column(default=False)
    is_published: Mapped[bool] = mapped_column(default=True)
    views: Mapped[int] = mapped_column(Integer, default=0)

    university: Mapped[University] = relationship(back_populates="programs")
    department: Mapped[Optional[Department]] = relationship()
    requirement: Mapped[Optional["ProgramRequirement"]] = relationship(
        back_populates="program", uselist=False, cascade="all, delete-orphan")
    intakes: Mapped[List["ProgramIntake"]] = relationship(
        back_populates="program", cascade="all, delete-orphan")


class ProgramRequirement(Base, TimestampMixin, VerificationMixin):
    __tablename__ = "program_requirements"
    id: Mapped[int] = mapped_column(primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id"), unique=True)
    min_qualification: Mapped[Optional[str]] = mapped_column(String(255))
    min_cgpa: Mapped[Optional[float]] = mapped_column(Float)
    cgpa_scale: Mapped[Optional[float]] = mapped_column(Float, default=4.0)
    relevant_majors: Mapped[List[str]] = mapped_column(JSONType, default=list)
    required_subjects: Mapped[List[str]] = mapped_column(JSONType, default=list)
    prerequisites: Mapped[List[str]] = mapped_column(JSONType, default=list)
    degree_equivalency: Mapped[Optional[str]] = mapped_column(Text)
    study_gap_policy: Mapped[Optional[str]] = mapped_column(String(255))
    max_study_gap_years: Mapped[Optional[int]] = mapped_column(Integer)
    work_experience_years: Mapped[Optional[float]] = mapped_column(Float)
    research_experience: Mapped[Optional[str]] = mapped_column(Text)
    ielts_overall: Mapped[Optional[float]] = mapped_column(Float)
    ielts_band_min: Mapped[Optional[float]] = mapped_column(Float)
    toefl_ibt: Mapped[Optional[float]] = mapped_column(Float)
    pte_academic: Mapped[Optional[float]] = mapped_column(Float)
    duolingo: Mapped[Optional[float]] = mapped_column(Float)
    cambridge: Mapped[Optional[str]] = mapped_column(String(60))
    moi_accepted: Mapped[Optional[bool]] = mapped_column(default=None)
    other_english_tests: Mapped[List[str]] = mapped_column(JSONType, default=list)
    gre_required: Mapped[Optional[bool]] = mapped_column(default=None)
    gre_score: Mapped[Optional[str]] = mapped_column(String(60))
    gmat_required: Mapped[Optional[bool]] = mapped_column(default=None)
    gmat_score: Mapped[Optional[str]] = mapped_column(String(60))
    documents: Mapped[List[str]] = mapped_column(JSONType, default=list)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    program: Mapped[Program] = relationship(back_populates="requirement")


class ProgramIntake(Base, TimestampMixin, VerificationMixin):
    """§29 - intakes are stored per program, never assumed university-wide."""
    __tablename__ = "program_intakes"
    id: Mapped[int] = mapped_column(primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id"), index=True)
    label: Mapped[str] = mapped_column(String(80))            # "Fall 2027"
    term: Mapped[Optional[str]] = mapped_column(String(40))   # Fall / Spring / January
    month: Mapped[Optional[int]] = mapped_column(Integer)
    year: Mapped[Optional[int]] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="OPEN")  # OPEN/CLOSED/UPCOMING/ROLLING
    application_opens: Mapped[Optional[date]] = mapped_column(Date)
    application_deadline: Mapped[Optional[date]] = mapped_column(Date)
    class_start: Mapped[Optional[date]] = mapped_column(Date)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    program: Mapped[Program] = relationship(back_populates="intakes")


class Scholarship(Base, TimestampMixin, SeoMixin, VerificationMixin):
    __tablename__ = "scholarships"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    slug: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    provider: Mapped[Optional[str]] = mapped_column(String(200))
    university_id: Mapped[Optional[int]] = mapped_column(ForeignKey("universities.id"), index=True)
    country_id: Mapped[Optional[int]] = mapped_column(ForeignKey("countries.id"), index=True)
    degree_levels: Mapped[List[str]] = mapped_column(JSONType, default=list)
    disciplines: Mapped[List[str]] = mapped_column(JSONType, default=list)
    amount_type: Mapped[str] = mapped_column(String(30), default="PERCENTAGE")  # PERCENTAGE/FIXED/FULL/VARIABLE
    amount_value: Mapped[Optional[float]] = mapped_column(Float)
    percentage: Mapped[Optional[float]] = mapped_column(Float)
    currency: Mapped[Optional[str]] = mapped_column(String(8), default="USD")
    covers_tuition: Mapped[bool] = mapped_column(default=False)
    covers_living: Mapped[bool] = mapped_column(default=False)
    stipend: Mapped[Optional[str]] = mapped_column(String(160))
    eligibility_summary: Mapped[Optional[str]] = mapped_column(Text)
    eligible_nationalities: Mapped[List[str]] = mapped_column(JSONType, default=list)
    min_cgpa: Mapped[Optional[float]] = mapped_column(Float)
    cgpa_scale: Mapped[Optional[float]] = mapped_column(Float, default=4.0)
    min_ielts: Mapped[Optional[float]] = mapped_column(Float)
    other_criteria: Mapped[List[str]] = mapped_column(JSONType, default=list)
    deadline: Mapped[Optional[date]] = mapped_column(Date)
    application_method: Mapped[Optional[str]] = mapped_column(Text)
    is_featured: Mapped[bool] = mapped_column(default=False)
    is_published: Mapped[bool] = mapped_column(default=True)
    university: Mapped[Optional[University]] = relationship()
    country: Mapped[Optional[Country]] = relationship()


class ResearchArea(Base, TimestampMixin):
    __tablename__ = "research_areas"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    slug: Mapped[str] = mapped_column(String(180), unique=True, index=True)
    parent: Mapped[Optional[str]] = mapped_column(String(160))
    keywords: Mapped[List[str]] = mapped_column(JSONType, default=list)


class Professor(Base, TimestampMixin, VerificationMixin):
    """§24/§25 - faculty intelligence with a strict email-provenance policy."""
    __tablename__ = "professors"
    id: Mapped[int] = mapped_column(primary_key=True)
    university_id: Mapped[int] = mapped_column(ForeignKey("universities.id"), index=True)
    department_id: Mapped[Optional[int]] = mapped_column(ForeignKey("departments.id"), index=True)
    full_name: Mapped[str] = mapped_column(String(200), index=True)
    slug: Mapped[str] = mapped_column(String(240), unique=True, index=True)
    title: Mapped[Optional[str]] = mapped_column(String(160))
    photo_url: Mapped[Optional[str]] = mapped_column(String(600))
    email: Mapped[Optional[str]] = mapped_column(String(200))
    email_status: Mapped[str] = mapped_column(String(32), default="UNAVAILABLE")
    email_source_url: Mapped[Optional[str]] = mapped_column(String(600))
    office: Mapped[Optional[str]] = mapped_column(String(200))
    profile_url: Mapped[Optional[str]] = mapped_column(String(600))
    google_scholar: Mapped[Optional[str]] = mapped_column(String(600))
    orcid: Mapped[Optional[str]] = mapped_column(String(120))
    researchgate: Mapped[Optional[str]] = mapped_column(String(600))
    linkedin: Mapped[Optional[str]] = mapped_column(String(600))
    personal_site: Mapped[Optional[str]] = mapped_column(String(600))
    bio: Mapped[Optional[str]] = mapped_column(Text)
    research_interests: Mapped[List[str]] = mapped_column(JSONType, default=list)
    research_keywords: Mapped[List[str]] = mapped_column(JSONType, default=list)
    lab_name: Mapped[Optional[str]] = mapped_column(String(200))
    lab_url: Mapped[Optional[str]] = mapped_column(String(600))
    funding_notes: Mapped[Optional[str]] = mapped_column(Text)
    accepting_phd: Mapped[str] = mapped_column(String(20), default="UNKNOWN")  # YES/NO/UNKNOWN
    supervision_notes: Mapped[Optional[str]] = mapped_column(Text)
    h_index: Mapped[Optional[int]] = mapped_column(Integer)
    university: Mapped[University] = relationship(back_populates="professors")
    department: Mapped[Optional[Department]] = relationship()
    publications: Mapped[List["Publication"]] = relationship(
        back_populates="professor", cascade="all, delete-orphan")


class Publication(Base, TimestampMixin):
    __tablename__ = "professor_publications"
    id: Mapped[int] = mapped_column(primary_key=True)
    professor_id: Mapped[int] = mapped_column(ForeignKey("professors.id"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    venue: Mapped[Optional[str]] = mapped_column(String(300))
    year: Mapped[Optional[int]] = mapped_column(Integer)
    url: Mapped[Optional[str]] = mapped_column(String(600))
    doi: Mapped[Optional[str]] = mapped_column(String(200))
    keywords: Mapped[List[str]] = mapped_column(JSONType, default=list)
    professor: Mapped[Professor] = relationship(back_populates="publications")

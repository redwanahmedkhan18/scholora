"""Read-only evidence corpus reconciliation (Campaign 35).

Production and the local reference corpus are **not** the same dataset, and they never will be by
accident. Production holds a seed set of claims; the reference corpus holds far more, with its own
row ids, its own institutions and its own review history. Copying one over the other would silently
rewrite verified facts, detach provenance and turn machine recommendations into human decisions.

So reconciliation here is a *classification* exercise, not an import:

* every candidate is read from both sides and placed in exactly one class (see :data:`CLASSES`);
* identity is resolved by name/slug/alias, never by row id (an id in one database means nothing in
  the other);
* ambiguity is refused, not guessed - a name that resolves to two institutions is a finding, not a
  first match;
* nothing is written. There is no apply path in this module by design: a later import must be
  separately authorized, transactional, idempotent and reversible, and it must be built on top of
  this manifest rather than around it.

The manifest is deterministic: candidates are sorted by a stable key and a content hash is computed
over the canonical JSON, so two runs over unchanged databases produce byte-identical output.

Invariants enforced by construction (and pinned by tests):

* a local ``VERIFIED`` claim is never proposed as importable - only a human reviewer can verify;
* a local ``NEEDS_REVIEW`` claim is at most a *safe additive candidate*, never a decision;
* an existing production claim is never proposed for overwrite, whatever its lifecycle state;
* a candidate whose institution or programme cannot be resolved to exactly one production row is
  refused as ``IDENTITY_CONFLICT`` / ``PROGRAMME_SCOPE_MISMATCH``;
* a claim whose source is unreachable or past its review date is ``SOURCE_OUTDATED``, not evidence.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.crm import DataVerification
from app.models.education import Country, Program, ProgramIntake, Scholarship, University, UniversityAlias
from app.services.institutions import normalize_name

MANIFEST_VERSION = "campaign35.reconciliation.v1"

#: Every class a candidate can receive. Exactly one is assigned.
CLASSES: Tuple[str, ...] = (
    "EXACT_MATCH",
    "SAFE_ADDITIVE_CANDIDATE",
    "POTENTIAL_DUPLICATE",
    "IDENTITY_CONFLICT",
    "PROGRAMME_SCOPE_MISMATCH",
    "SOURCE_OUTDATED",
    "INSUFFICIENT_EVIDENCE",
    "REQUIRES_HUMAN_DECISION",
    "EXCLUDED",
)

#: Classes whose members could be imported by a later authorized campaign, in the only sense that
#: matters here: "worth a reviewer's time", never "safe to apply unattended".
REVIEWABLE = ("SAFE_ADDITIVE_CANDIDATE", "REQUIRES_HUMAN_DECISION")

#: Entity types this module understands. Anything else is excluded rather than guessed at.
SUPPORTED_ENTITIES = ("university", "program", "program_requirement", "program_intake",
                      "scholarship", "country")

#: A claim whose source the trust policy cannot cite. Third-party aggregators and placeholder
#: domains are never treated as evidence, however confidently they are worded.
_NOT_EVIDENCE_HOSTS = ("example.com", "example.org", "example.net", "localhost")

#: Statuses that already constitute a human decision. They are reported, never modified.
_DECIDED = ("VERIFIED", "CONFLICTING", "OUTDATED", "REJECTED")

#: Fields that describe Scholara's own curation rather than a fact about the world. There is
#: nothing for a source to attest to, so a "claim" about one of these is bookkeeping that
#: happens to look like evidence. Importing it would inflate an evidence corpus with rows no
#: reviewer could ever verify against a university's website.
_INTERNAL_FIELDS = frozenset({"priority", "partner_status", "is_featured", "is_published"})


class ReconciliationRefused(RuntimeError):
    """The inputs are inconsistent in a way that must stop the run rather than produce a manifest."""


@dataclass
class CorpusRow:
    """One claim as read from a corpus. Deliberately free of ORM identity."""

    claim_id: int
    entity_type: str
    entity_id: int
    field_name: str
    field_value: Optional[str]
    source_url: Optional[str]
    source_type: Optional[str]
    status: str
    verified_at: Optional[str] = None
    review_due_at: Optional[str] = None
    verified_by_present: bool = False
    retrieved_at: Optional[str] = None

    @property
    def source_host(self) -> Optional[str]:
        if not self.source_url:
            return None
        host = (urlparse(self.source_url).hostname or "").lower()
        return host or None

    def identity_key(self) -> Tuple[str, str, str]:
        """What makes two claims "the same claim" across corpora.

        Not the id - ids are per-database. A claim is identified by what it attests to and where
        the evidence came from, because two rows asserting the same field of the same entity from
        the same official host are duplicates even when the surrounding rows differ.
        """
        return (self.entity_type, self.field_name, self.source_host or "")


@dataclass
class InstitutionResolution:
    """The outcome of asking "which production institution is this?"."""

    matched: List[int] = field(default_factory=list)
    by: str = ""            # slug | name | alias | none
    ambiguous_with: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return len(self.matched) == 1


class Catalogue:
    """An immutable snapshot of one corpus's catalogue, keyed for identity resolution."""

    def __init__(self, universities: Sequence[Dict[str, Any]],
                 programmes: Sequence[Dict[str, Any]],
                 aliases: Sequence[Dict[str, Any]], countries: Sequence[Dict[str, Any]],
                 intakes: Sequence[Dict[str, Any]] = (),
                 scholarships: Sequence[Dict[str, Any]] = ()):
        self.universities = {u["id"]: u for u in universities}
        self.programmes = {p["id"]: p for p in programmes}
        self.countries = {c["id"]: c for c in countries}
        self.intakes = {i["id"]: i for i in intakes}
        self.scholarships = {s["id"]: s for s in scholarships}
        self._by_slug: Dict[str, List[int]] = {}
        self._by_name: Dict[str, List[int]] = {}
        self._by_alias: Dict[str, List[int]] = {}
        for u in universities:
            self._by_slug.setdefault((u["slug"] or "").lower(), []).append(u["id"])
            self._by_name.setdefault(normalize_name(u["name"]), []).append(u["id"])
        for a in aliases:
            self._by_alias.setdefault(normalize_name(a["name"]), []).append(a["university_id"])
        self._programme_by_slug = {(p["slug"] or "").lower(): p["id"] for p in programmes}
        self._programme_by_name: Dict[Tuple[int, str], List[int]] = {}
        for p in programmes:
            key = (p["university_id"], normalize_name(p.get("name") or ""))
            self._programme_by_name.setdefault(key, []).append(p["id"])
        self._country_by_slug = {(c["slug"] or "").lower(): c["id"] for c in countries}
        self._country_by_name = {normalize_name(c["name"]): c["id"] for c in countries}
        self._scholarship_by_slug = {(s["slug"] or "").lower(): s["id"] for s in scholarships}
        self._intake_by_label: Dict[Tuple[int, str], List[int]] = {}
        for i in intakes:
            key = (i["program_id"], normalize_name(i.get("label") or ""))
            self._intake_by_label.setdefault(key, []).append(i["id"])

    def resolve_university(self, row: Dict[str, Any]) -> InstitutionResolution:
        """Slug, then official name, then recorded alias. Ambiguity is reported, never resolved."""
        slug = (row.get("slug") or "").lower()
        if slug and slug in self._by_slug:
            hits = self._by_slug[slug]
            return InstitutionResolution(matched=list(hits), by="slug")
        for by, key, table in (("name", normalize_name(row.get("name") or ""), self._by_name),
                               ("alias", normalize_name(row.get("name") or ""), self._by_alias)):
            hits = table.get(key, []) if key else []
            if len(hits) == 1:
                return InstitutionResolution(matched=list(hits), by=by)
            if len(hits) > 1:
                names = [self.universities[i]["slug"] for i in sorted(set(hits))]
                return InstitutionResolution(matched=list(set(hits)), by=by, ambiguous_with=names)
        return InstitutionResolution()

    def resolve_programme(self, *, university_id: Optional[int],
                          slug: Optional[str], name: Optional[str]) -> InstitutionResolution:
        if slug and (slug or "").lower() in self._programme_by_slug:
            return InstitutionResolution(matched=[self._programme_by_slug[slug.lower()]], by="slug")
        if university_id is None or not name:
            return InstitutionResolution()
        hits = self._programme_by_name.get((university_id, normalize_name(name)), [])
        return InstitutionResolution(matched=list(hits), by="name")

    def resolve_country(self, row: Dict[str, Any]) -> InstitutionResolution:
        slug = (row.get("slug") or "").lower()
        if slug and slug in self._country_by_slug:
            return InstitutionResolution(matched=[self._country_by_slug[slug]], by="slug")
        key = normalize_name(row.get("name") or "")
        if key and key in self._country_by_name:
            return InstitutionResolution(matched=[self._country_by_name[key]], by="name")
        return InstitutionResolution()

    def resolve_scholarship(self, row: Dict[str, Any]) -> InstitutionResolution:
        slug = (row.get("slug") or "").lower()
        if slug and slug in self._scholarship_by_slug:
            return InstitutionResolution(matched=[self._scholarship_by_slug[slug]], by="slug")
        return InstitutionResolution()

    def resolve_intake(self, *, program_id: Optional[int],
                       label: Optional[str]) -> InstitutionResolution:
        """An intake is identified by its programme plus its label, never by its row id."""
        if program_id is None or not label:
            return InstitutionResolution()
        hits = self._intake_by_label.get((program_id, normalize_name(label)), [])
        return InstitutionResolution(matched=list(hits), by="label") if hits else InstitutionResolution()


def read_catalogue(db: Session) -> Catalogue:
    """Institutions, programmes, aliases, countries, intakes and scholarships. Read-only."""
    universities = [dict(r) for r in db.execute(
        select(University.id, University.slug, University.name, University.country_id,
               University.is_published)
    ).mappings().all()]
    programmes = [dict(r) for r in db.execute(
        select(Program.id, Program.slug, Program.name, Program.university_id,
               Program.degree_level, Program.is_published)
    ).mappings().all()]
    aliases = [dict(r) for r in db.execute(
        select(UniversityAlias.university_id, UniversityAlias.name, UniversityAlias.kind)
    ).mappings().all()]
    countries = [dict(r) for r in db.execute(
        select(Country.id, Country.slug, Country.name, Country.iso2, Country.kind)
    ).mappings().all()]
    intakes = [dict(r) for r in db.execute(
        select(ProgramIntake.id, ProgramIntake.program_id, ProgramIntake.label)
    ).mappings().all()]
    scholarships = [dict(r) for r in db.execute(
        select(Scholarship.id, Scholarship.slug, Scholarship.name, Scholarship.university_id)
    ).mappings().all()]
    return Catalogue(universities, programmes, aliases, countries, intakes, scholarships)


def read_claims(db: Session) -> List[CorpusRow]:
    """Every claim in the corpus, as :class:`CorpusRow`. Read-only, ordered for determinism."""
    rows = db.execute(
        select(DataVerification.id, DataVerification.entity_type, DataVerification.entity_id,
               DataVerification.field_name, DataVerification.field_value,
               DataVerification.source_url, DataVerification.source_type,
               DataVerification.status, DataVerification.verified_at,
               DataVerification.review_due_at, DataVerification.verified_by,
               DataVerification.retrieved_at)
        .order_by(DataVerification.entity_type, DataVerification.entity_id,
                  DataVerification.field_name, DataVerification.id)
    ).mappings().all()
    out: List[CorpusRow] = []
    for r in rows:
        out.append(CorpusRow(
            claim_id=int(r["id"]),
            entity_type=(r["entity_type"] or "").lower(),
            entity_id=int(r["entity_id"]),
            field_name=r["field_name"] or "",
            field_value=r["field_value"],
            source_url=r["source_url"],
            source_type=r["source_type"],
            status=(r["status"] or "NEEDS_REVIEW").upper(),
            verified_at=_stamp(r["verified_at"]),
            review_due_at=_stamp(r["review_due_at"]),
            verified_by_present=bool(r["verified_by"]),
            retrieved_at=_stamp(r["retrieved_at"]),
        ))
    return out


def _stamp(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
    return str(value)


def _reason(cls: str, detail: str) -> str:
    return f"{cls}: {detail}" if detail else cls


def classify(*, source_row: CorpusRow, source_catalogue: Catalogue,
             target_claims: Iterable[CorpusRow], target_catalogue: Catalogue,
             now: Optional[datetime] = None) -> Dict[str, Any]:
    """Place one source claim in exactly one class and say why.

    The order of the checks is the policy: first "is this evidence at all", then "does it name
    something production has exactly once", then "does production already hold this claim".
    """
    now = now or datetime.now(timezone.utc)
    entry: Dict[str, Any] = {
        "source_claim_id": source_row.claim_id,
        "entity_type": source_row.entity_type,
        "field_name": source_row.field_name,
        "claim_status": source_row.status,
        "source_url": source_row.source_url,
        "source_type": source_row.source_type,
        "source_host": source_row.source_host,
        "retrieved_at": source_row.retrieved_at,
        "verified_at": source_row.verified_at,
        "review_due_at": source_row.review_due_at,
        "target_claim_ids": [],
        "target_entity": None,
        "proposed_action": "none",
        "risk": "low",
    }

    def done(cls: str, detail: str, *, action: str = "none", risk: str = "low") -> Dict[str, Any]:
        entry["classification"] = cls
        entry["matching_rationale"] = _reason(cls, detail)
        entry["proposed_action"] = action
        entry["risk"] = risk
        return entry

    # 1. Scope of the mechanism itself.
    if source_row.entity_type not in SUPPORTED_ENTITIES:
        return done("EXCLUDED", f"entity type '{source_row.entity_type}' is not reconciled")

    # 2. Is the source citable at all?
    host = source_row.source_host
    if not host:
        return done("INSUFFICIENT_EVIDENCE", "no source URL, so there is nothing to cite")
    if any(host == bad or host.endswith("." + bad) for bad in _NOT_EVIDENCE_HOSTS):
        return done("EXCLUDED", f"placeholder host '{host}' is not evidence")
    if source_row.status in ("REJECTED", "DEMO", "DEMONSTRATION"):
        return done("EXCLUDED", f"lifecycle state {source_row.status} is not importable")
    if source_row.field_name in _INTERNAL_FIELDS:
        return done("EXCLUDED",
                    f"'{source_row.field_name}' is an internal curation field, so there is no "
                    "external fact for it to attest")

    # 3-4. Resolve the entity the claim is *about*. Identities are matched by slug, name, alias,
    #      programme scope and intake label - never by row id, which means nothing across corpora.
    resolution = _resolve_target(source_row, source_catalogue, target_catalogue)
    entry.update(resolution.get("context") or {})
    if resolution.get("class"):
        return done(resolution["class"], resolution["detail"], risk=resolution.get("risk", "low"))
    entry["target_entity"] = resolution["entity"]

    # 6. What does the target already hold for this entity and field? The entity is always
    #    resolved by this point, so the comparison is scoped to one target row - never to every
    #    claim of the same type, which would compare unrelated institutions.
    entry_entity_id = entry["target_entity"]["id"]
    same_field = [
        t for t in target_claims
        if t.entity_type == entry["entity_type"] and t.field_name == source_row.field_name
        and t.entity_id == entry_entity_id
    ]
    identical = [t for t in same_field
                 if t.source_host == source_row.source_host and t.status == source_row.status]
    contradicted = [t for t in same_field if t not in identical]

    entry["target_claim_ids"] = sorted(t.claim_id for t in same_field)
    if identical:
        return done("EXACT_MATCH",
                    "the target already holds this claim for this entity, field and source host",
                    action="none")
    if contradicted:
        statuses = sorted({t.status for t in contradicted})
        return done("POTENTIAL_DUPLICATE",
                    "the target holds a different claim for the same entity and field with "
                    f"status {', '.join(statuses)}; neither may overwrite the other",
                    action="none", risk="high")

    # 7. Staleness of the evidence itself.
    if source_row.review_due_at:
        try:
            due = datetime.fromisoformat(source_row.review_due_at)
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            if due < now:
                return done("SOURCE_OUTDATED",
                            f"review was due {source_row.review_due_at}; the claim needs "
                            "re-verification before it can be evidence")
        except ValueError:
            pass

    # 8. Finally, a claim with no counterpart. Only an undecided claim may be proposed, and only
    #    as something a reviewer looks at - a local VERIFIED row is a recommendation, not a
    #    decision, and promoting it would fabricate a human verification that never happened.
    if source_row.status in _DECIDED:
        return done("REQUIRES_HUMAN_DECISION",
                    f"the source holds this as {source_row.status}; a local decision cannot be "
                    "imported as a production decision",
                    action="queue for human verification", risk="medium")
    if source_row.status != "NEEDS_REVIEW":
        return done("INSUFFICIENT_EVIDENCE",
                    f"unrecognised lifecycle state '{source_row.status}'")
    return done("SAFE_ADDITIVE_CANDIDATE",
                "no counterpart in the target; safe to add as an *undecided* claim for review",
                action="queue as NEEDS_REVIEW for human verification", risk="low")


def _blocked(cls: str, detail: str, risk: str = "low",
             context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"entity": None, "university_id": None, "class": cls, "detail": detail,
            "risk": risk, "context": context or {}}


def _resolved(entity: Dict[str, Any], context: Optional[Dict[str, Any]] = None, *,
              university_id: Optional[int] = None) -> Dict[str, Any]:
    return {"entity": entity, "university_id": university_id, "class": None, "detail": "",
            "risk": "low", "context": context or {}}


def _resolve_target(row: CorpusRow, src: Catalogue, tgt: Catalogue) -> Dict[str, Any]:
    """Which single target entity does this claim attach to, and can it attach to anything at all?

    Four answers, and only the first allows a proposal:

    * resolved - exactly one target row, with the path that found it;
    * ``IDENTITY_CONFLICT`` - two target rows claim this identity, or the source row is
      incoherent, so nothing may be attached;
    * ``PROGRAMME_SCOPE_MISMATCH`` - the programme/intake does not belong where the claim says;
    * ``EXCLUDED`` - the entity is simply not in the target catalogue yet. Evidence cannot be
      attached to a row that does not exist, and creating that row is a catalogue import, not an
      evidence import, so these are reported as gaps rather than proposed as additions.
    """
    kind = row.entity_type

    if kind == "university":
        source_uni = src.universities.get(row.entity_id)
        if source_uni is None:
            return _blocked("IDENTITY_CONFLICT",
                            "the claim points at an institution the source corpus does not contain",
                            "high")
        ctx = {"institution": {"source_slug": source_uni["slug"],
                               "source_name": source_uni["name"]}}
        hit = tgt.resolve_university(source_uni)
        if not hit.matched:
            return _blocked("EXCLUDED",
                            f"institution '{source_uni['slug']}' is not in the target catalogue",
                            "medium", ctx)
        if not hit.ok:
            ctx["institution"]["ambiguous_with"] = hit.ambiguous_with
            return _blocked("IDENTITY_CONFLICT",
                            f"'{source_uni['name']}' resolves to {len(hit.matched)} target "
                            "institutions by " + hit.by, "high", ctx)
        target = tgt.universities[hit.matched[0]]
        ctx["institution"].update({"resolved_by": hit.by, "target_slug": target["slug"]})
        return _resolved({"type": "university", "id": target["id"], "slug": target["slug"]},
                         ctx, university_id=target["id"])

    if kind == "country":
        source_country = src.countries.get(row.entity_id)
        if source_country is None:
            return _blocked("IDENTITY_CONFLICT",
                            "the claim points at a country the source corpus does not contain",
                            "high")
        country_ctx = {"institution": {"source_slug": source_country["slug"],
                                       "source_name": source_country["name"]}}
        hit = tgt.resolve_country(source_country)
        if not hit.matched:
            return _blocked("EXCLUDED",
                            f"destination '{source_country['slug']}' is not in the target "
                            "catalogue", "medium", country_ctx)
        target = tgt.countries[hit.matched[0]]
        country_ctx["institution"].update({"resolved_by": hit.by, "target_slug": target["slug"]})
        return _resolved({"type": "country", "id": target["id"], "slug": target["slug"]},
                         country_ctx)

    if kind == "scholarship":
        source_award = src.scholarships.get(row.entity_id)
        if source_award is None:
            return _blocked("IDENTITY_CONFLICT",
                            "the claim points at a scholarship the source corpus does not contain",
                            "high")
        award_ctx = {"award": {"source_slug": source_award["slug"],
                               "source_name": source_award["name"]}}
        hit = tgt.resolve_scholarship(source_award)
        if not hit.matched:
            return _blocked("EXCLUDED",
                            f"scholarship '{source_award['slug']}' is not in the target catalogue",
                            "medium", award_ctx)
        target = tgt.scholarships[hit.matched[0]]
        award_ctx["award"].update({"resolved_by": hit.by})
        return _resolved({"type": "scholarship", "id": target["id"], "slug": target["slug"]},
                         award_ctx)

    # programme-bearing claim types -------------------------------------------------------
    source_programme, intake_label = _owner_programme(row, src)
    if source_programme is None:
        return _blocked("PROGRAMME_SCOPE_MISMATCH",
                        "the claim's programme cannot be determined in the source corpus", "high")
    prog_ctx: Dict[str, Any] = {"programme": {"source_slug": source_programme["slug"],
                                         "source_name": source_programme.get("name"),
                                         "degree_level": source_programme.get("degree_level")}}
    if intake_label is not None:
        prog_ctx["programme"]["source_intake"] = intake_label
    source_uni = src.universities.get(source_programme["university_id"])
    if source_uni is None:
        return _blocked("PROGRAMME_SCOPE_MISMATCH",
                        "the programme's institution is missing from the source corpus", "high",
                        prog_ctx)
    uni_hit = tgt.resolve_university(source_uni)
    if not uni_hit.matched:
        return _blocked("EXCLUDED",
                        f"institution '{source_uni['slug']}' is not in the target catalogue",
                        "medium", prog_ctx)
    if not uni_hit.ok:
        return _blocked("IDENTITY_CONFLICT",
                        f"'{source_uni['name']}' resolves to {len(uni_hit.matched)} target "
                        "institutions by " + uni_hit.by, "high", prog_ctx)
    target_uni = tgt.universities[uni_hit.matched[0]]
    prog_ctx["institution"] = {"source_slug": source_uni["slug"], "source_name": source_uni["name"],
                               "resolved_by": uni_hit.by, "target_slug": target_uni["slug"]}

    prog_hit = tgt.resolve_programme(university_id=target_uni["id"],
                                     slug=source_programme["slug"],
                                     name=source_programme.get("name"))
    if not prog_hit.matched:
        return _blocked("EXCLUDED",
                        f"programme '{source_programme['slug']}' is not in the target catalogue "
                        "under that institution", "medium", prog_ctx)
    if not prog_hit.ok:
        return _blocked("PROGRAMME_SCOPE_MISMATCH",
                        f"programme resolves to {len(prog_hit.matched)} target rows", "high",
                        prog_ctx)
    target_prog = tgt.programmes[prog_hit.matched[0]]
    if target_prog["university_id"] != target_uni["id"]:
        return _blocked("PROGRAMME_SCOPE_MISMATCH",
                        "the resolved programme sits under a different institution in the target",
                        "high", prog_ctx)
    prog_ctx["programme"].update({"target_slug": target_prog["slug"],
                                  "resolved_by": prog_hit.by})

    if row.entity_type != "program_intake":
        return _resolved({"type": "program", "id": target_prog["id"],
                          "slug": target_prog["slug"],
                          "university_id": target_prog["university_id"]},
                         prog_ctx, university_id=target_uni["id"])

    intake_hit = tgt.resolve_intake(program_id=target_prog["id"], label=intake_label)
    if not intake_hit.matched:
        return _blocked("EXCLUDED",
                        f"intake '{intake_label}' is not in the target catalogue for that "
                        "programme", "medium", prog_ctx)
    if not intake_hit.ok:
        return _blocked("PROGRAMME_SCOPE_MISMATCH",
                        f"intake resolves to {len(intake_hit.matched)} target rows", "high",
                        prog_ctx)
    return _resolved({"type": "program_intake", "id": intake_hit.matched[0],
                      "label": intake_label, "program_id": target_prog["id"],
                      "university_id": target_uni["id"]},
                     prog_ctx, university_id=target_uni["id"])


def _owner_programme(row: CorpusRow, cat: Catalogue) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The programme a claim belongs to, plus the intake label when the claim is intake-scoped.

    An intake claim's ``entity_id`` is an intake row id, not a programme id. Treating the two as
    interchangeable is how eight hundred deadline claims would attach to the wrong programme.
    """
    if row.entity_type in ("program", "program_requirement"):
        return cat.programmes.get(row.entity_id), None
    if row.entity_type == "program_intake":
        intake = cat.intakes.get(row.entity_id)
        if intake is None:
            return None, None
        programme = cat.programmes.get(intake["program_id"])
        return programme, intake.get("label")
    return None, None


def build_manifest(*, source_db: Session, target_db: Session,
                   now: Optional[datetime] = None,
                   source_label: str = "source", target_label: str = "target") -> Dict[str, Any]:
    """Classify every source claim against the target corpus. Writes nothing, ever."""
    source_catalogue = read_catalogue(source_db)
    target_catalogue = read_catalogue(target_db)
    source_claims = read_claims(source_db)
    target_claims = read_claims(target_db)

    candidates = [
        classify(source_row=row, source_catalogue=source_catalogue,
                 target_claims=target_claims, target_catalogue=target_catalogue, now=now)
        for row in source_claims
    ]
    candidates.sort(key=lambda c: (c["entity_type"], c["field_name"], c["source_claim_id"]))

    counts = {cls: 0 for cls in CLASSES}
    for c in candidates:
        counts[c["classification"]] += 1

    gaps = _catalogue_gaps(source_catalogue, target_catalogue, candidates)

    manifest: Dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "source": {
            "label": source_label,
            "claims": len(source_claims),
            "universities": len(source_catalogue.universities),
            "programmes": len(source_catalogue.programmes),
            "countries": len(source_catalogue.countries),
        },
        "target": {
            "label": target_label,
            "claims": len(target_claims),
            "universities": len(target_catalogue.universities),
            "programmes": len(target_catalogue.programmes),
            "countries": len(target_catalogue.countries),
            "target_claim_ids": sorted(t.claim_id for t in target_claims),
        },
        "counts_by_classification": counts,
        "catalogue_gaps": gaps,
        "candidates": candidates,
        "safety": {
            "writes_performed": 0,
            "apply_supported": False,
            "note": ("This manifest is a proposal for human review. No claim is imported, "
                     "verified or modified by producing it."),
        },
    }
    manifest["content_hash"] = manifest_hash(manifest)
    manifest["stable_hash"] = stable_hash(manifest)
    return manifest


def _catalogue_gaps(source: Catalogue, target: Catalogue,
                    candidates: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """What the source corpus knows about that the target does not have at all.

    A gap is not evidence and is never proposed for import: creating an institution, programme or
    intake is a catalogue import with its own review, sources and authorization. Recording the gap
    anyway is what stops the next campaign from reading "3,000 safe candidates" as "3,000 claims
    one click away".
    """
    blocked: Dict[Tuple[str, str], int] = {}
    for c in candidates:
        if c["classification"] != "EXCLUDED" or c["target_entity"] is not None:
            continue
        key = c.get("institution", {}).get("source_slug") or c.get("programme", {}).get(
            "source_slug") or c.get("award", {}).get("source_slug") or "unknown"
        blocked[(c["entity_type"], key)] = blocked.get((c["entity_type"], key), 0) + 1

    universities = []
    for u in sorted(source.universities.values(), key=lambda r: r["slug"]):
        if target.resolve_university(u).matched:
            continue
        universities.append({
            "slug": u["slug"], "name": u["name"],
            "claims_blocked": blocked.get(("university", u["slug"]), 0),
        })
    programmes = []
    for p in sorted(source.programmes.values(), key=lambda r: r["slug"]):
        owner = source.universities.get(p["university_id"])
        if owner is None:
            continue
        uni_hit = target.resolve_university(owner)
        if uni_hit.ok and target.resolve_programme(university_id=uni_hit.matched[0],
                                                  slug=p["slug"], name=p.get("name")).matched:
            continue
        programmes.append({"slug": p["slug"], "university_slug": owner["slug"],
                           "claims_blocked": blocked.get(("program", p["slug"]), 0)})
    countries = sorted(c["slug"] for c in source.countries.values()
                       if not target.resolve_country(c).matched)
    scholarships = sorted(s["slug"] for s in source.scholarships.values()
                          if not target.resolve_scholarship(s).matched)
    return {
        "universities": universities,
        "universities_count": len(universities),
        "programmes": programmes,
        "programmes_count": len(programmes),
        "countries": countries,
        "scholarships_missing_count": len(scholarships),
        "note": ("These must be imported as catalogue records, with sources and review, before "
                 "any of their evidence can be attached."),
    }


def manifest_hash(manifest: Dict[str, Any]) -> str:
    """Stable hash of the classified content, excluding the generation timestamp.

    The timestamp is excluded on purpose: two runs against unchanged corpora must be comparable,
    and a hash that changes every second cannot answer "did anything change?".
    """
    body = {k: v for k, v in manifest.items() if k not in ("content_hash", "generated_at")}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: Candidate fields that are assigned when a corpus is *built*, not when it is *classified*.
#:
#: ``source_claim_id`` is the source database's own auto-increment id, and ``retrieved_at`` /
#: ``verified_at`` / ``review_due_at`` are stamped with the import-time clock. Two independent
#: rebuilds from the same versioned CSVs therefore assign different values to these fields even
#: though every logical claim is identical. Including them in the content hash made the hash an
#: instance fingerprint rather than a content fingerprint: three rebuilds of the same corpus
#: produced three different ``content_hash`` values while every classification was byte-identical
#: (Campaign 38 WT1 finding). ``stable_hash`` hashes the classification over a projection that drops
#: exactly these build-time fields, so it is equal for logically-identical corpora and can be
#: compared across rebuilds and campaigns.
_VOLATILE_CANDIDATE_FIELDS = ("source_claim_id", "retrieved_at", "verified_at", "review_due_at")


def stable_projection(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """The manifest with build-time-volatile fields removed, for a cross-rebuild content hash."""
    body = {k: v for k, v in manifest.items()
            if k not in ("content_hash", "generated_at", "stable_hash")}
    body["candidates"] = [
        {k: v for k, v in candidate.items() if k not in _VOLATILE_CANDIDATE_FIELDS}
        for candidate in body.get("candidates", [])
    ]
    return body


def stable_hash(manifest: Dict[str, Any]) -> str:
    """A content hash that is reproducible across independent rebuilds of the same corpus.

    Excludes the import-time fields in :data:`_VOLATILE_CANDIDATE_FIELDS` (and the generation
    timestamp), so two corpora with the same logical claims and the same target classification
    hash equally even though their row ids and import timestamps differ.
    """
    canonical = json.dumps(stable_projection(manifest), sort_keys=True,
                           separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def render_markdown(manifest: Dict[str, Any]) -> str:
    """A human-reviewable summary of the manifest. Structure only - no field values."""
    lines = [
        "# Evidence reconciliation manifest (read-only dry run)",
        "",
        f"* manifest: `{manifest['manifest_version']}`",
        f"* content hash: `{manifest['content_hash']}`",
        f"* stable hash: `{manifest.get('stable_hash', 'n/a')}` (reproducible across rebuilds)",
        f"* source: {manifest['source']['label']} - {manifest['source']['claims']} claims, "
        f"{manifest['source']['universities']} institutions, {manifest['source']['programmes']} programmes",
        f"* target: {manifest['target']['label']} - {manifest['target']['claims']} claims, "
        f"{manifest['target']['universities']} institutions, {manifest['target']['programmes']} programmes",
        "",
        "## Counts by classification",
        "",
        "| Classification | Count |",
        "|---|---|",
    ]
    for cls in CLASSES:
        lines.append(f"| `{cls}` | {manifest['counts_by_classification'].get(cls, 0)} |")
    lines += [
        "",
        "## Candidates requiring action",
        "",
        "| Source claim | Entity | Field | Class | Target claim ids | Rationale |",
        "|---|---|---|---|---|---|",
    ]
    actionable = [c for c in manifest["candidates"]
                  if c["classification"] not in ("EXACT_MATCH", "EXCLUDED")]
    for c in actionable:
        ids = ", ".join(str(i) for i in c["target_claim_ids"]) or "-"
        lines.append(
            f"| {c['source_claim_id']} | {c['entity_type']} | `{c['field_name']}` | "
            f"`{c['classification']}` | {ids} | {c['matching_rationale']} |")
    if not actionable:
        lines.append("| - | - | - | - | - | nothing to review |")
    lines += [
        "",
        "No write occurred while producing this manifest, and no import is authorized by it.",
        "",
    ]
    return "\n".join(lines)

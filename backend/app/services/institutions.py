"""Institution identity: names, former names and resolution (Campaign 24).

The catalogue already refuses to hold two institutions for one campus, but names are not stable:
institutions merge, rename and are known by abbreviations. This module is the single place that
answers "which institution is this name?", using the official name, any recorded alias, the slug, and
only then a unique substring match.

Rules:

* **An alias never creates an institution.** It points at the existing row, so a rename cannot
  produce a duplicate.
* **A name resolves to at most one institution.** Two matches is not a hit, it is an ambiguity, and
  the caller is told so rather than being handed the first row.
* **The rename carries its source.** ``source_url`` records where the institution states the change,
  so "Ryerson is now Toronto Metropolitan" is provenance, not an unsourced tidy-up.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.education import University, UniversityAlias

ALIAS_KINDS = ("FORMER_NAME", "LEGAL_NAME", "ABBREVIATION", "ALIAS")


def normalize_name(value: str) -> str:
    """Casefolded, punctuation-light, whitespace-collapsed. Used for identity, not for display."""
    text = (value or "").casefold()
    text = re.sub(r"[\u2019'`]", "", text)
    text = re.sub(r"[^a-z0-9\u00c0-\uffff]+", " ", text)
    return " ".join(text.split())


def aliases(db: Session, university_id: int) -> List[Dict[str, Any]]:
    rows = (db.query(UniversityAlias)
            .filter(UniversityAlias.university_id == university_id,
                    UniversityAlias.is_active.is_(True))
            .order_by(UniversityAlias.name)
            .all())
    return [{"name": a.name, "kind": a.kind, "source_url": a.source_url} for a in rows]


def add_alias(db: Session, *, university_id: int, name: str, kind: str = "ALIAS",
              source_url: Optional[str] = None) -> Optional[UniversityAlias]:
    """Record a name for an institution, idempotently. Never creates a university.

    Returns the existing row when the alias is already present. If another institution already owns
    that name the call raises ``ValueError`` - silently reassigning a name is how two institutions
    end up sharing an identity.
    """
    normalized = normalize_name(name)
    if not normalized:
        raise ValueError("an alias needs a name")
    kind = (kind or "ALIAS").upper()
    if kind not in ALIAS_KINDS:
        raise ValueError(f"alias kind must be one of {', '.join(ALIAS_KINDS)}")
    existing = (db.query(UniversityAlias)
                .filter(UniversityAlias.name_normalized == normalized).first())
    if existing is not None:
        if existing.university_id != university_id:
            raise ValueError(
                f"{name!r} already identifies another institution; record the rename on that record")
        return existing
    row = UniversityAlias(university_id=university_id, name=name.strip()[:255],
                          name_normalized=normalized, kind=kind, source_url=source_url)
    db.add(row)
    db.flush()
    return row


def resolve(db: Session, text: str, *, published_only: bool = True) -> Optional[University]:
    """The one institution this name identifies, or None when unknown or ambiguous."""
    matches = candidates(db, text, published_only=published_only)
    return matches[0] if len(matches) == 1 else None


def candidates(db: Session, text: str, *, published_only: bool = True,
               limit: int = 5) -> List[University]:
    """Institutions this name could mean, most exact first.

    Exact official name, then exact alias, then a unique substring. More than one distinct result at
    the substring stage is returned as-is so the caller can decline to choose.
    """
    normalized = normalize_name(text)
    if not normalized:
        return []
    base = select(University)
    if published_only:
        base = base.where(University.is_published.is_(True))

    exact = db.execute(base.where(func.lower(University.name) == normalized)).scalars().all()
    if exact:
        return list(exact)[:limit]

    alias_rows = (db.query(UniversityAlias)
                  .filter(UniversityAlias.name_normalized == normalized,
                          UniversityAlias.is_active.is_(True))
                  .all())
    if alias_rows:
        found = [u for u in (db.get(University, row.university_id) for row in alias_rows)
                 if u is not None and (u.is_published or not published_only)]
        if found:
            return found[:limit]

    like = f"%{normalized}%"
    alias_ids = select(UniversityAlias.university_id).where(
        UniversityAlias.name_normalized.like(like), UniversityAlias.is_active.is_(True))
    rows = db.execute(
        base.where(or_(func.lower(University.name).like(like), University.id.in_(alias_ids)))
        .order_by(func.length(University.name))
        .limit(limit)
    ).scalars().all()
    return list(rows)


def alias_clause(term: str):
    """SQL predicate matching an alias by substring, for a caller's existing search query."""
    like = f"%{normalize_name(term)}%"
    return University.id.in_(
        select(UniversityAlias.university_id).where(
            UniversityAlias.name_normalized.like(like), UniversityAlias.is_active.is_(True)))

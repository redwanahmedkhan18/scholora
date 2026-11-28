"""The canonical-origin contract, end to end.

The defect these tests exist for was invisible from the outside. ``site_settings.site_url``
defaulted to ``http://localhost:3000`` and the seed wrote that literal, so a fresh production
deployment that never configured ``PUBLIC_SITE_URL`` published a localhost canonical origin in
its sitemap (209 entries), its canonical tags, its Open Graph URLs and its JSON-LD — while every
page still returned ``200``. Nothing failed; the site was simply invisible to search engines.

Two protections are pinned here:

1. **No unsafe default.** An unconfigured install cannot invent a localhost canonical URL. In
   production a missing, plain-http or loopback ``PUBLIC_SITE_URL`` is a hard error.
2. **No destructive seeding.** Re-running the seed must not collide on the primary key, must not
   clobber an administrator's configured origin, and must not touch unrelated SEO fields.
"""
from __future__ import annotations

import pytest
from app.core import origins
from app.core.config import settings
from app.core.database import Base
from app.models.content import SiteSetting
from app.seed import initialize_site_settings, seeded_site_origin
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

API = "/api/v1"
ADMIN = f"{API}/admin"
VALID = "https://scholora-6ela.vercel.app"


# --------------------------------------------------------------- A. the origin policy

@pytest.mark.parametrize(
    "value,expected",
    [
        ("https://scholora-6ela.vercel.app", "https://scholora-6ela.vercel.app"),
        ("https://scholora-6ela.vercel.app/", "https://scholora-6ela.vercel.app"),
        ("  https://Example.COM/  ", "https://example.com"),
        ('"https://example.com"', "https://example.com"),
    ],
)
def test_valid_origins_are_normalised(value, expected):
    assert origins.normalize_site_origin(value) == expected


@pytest.mark.parametrize(
    "value,reason",
    [
        ("", "not set"),
        ("   ", "not set"),
        ("example.com", "must start with http"),
        ("ftp://example.com", "must start with http"),
        ("javascript:alert(1)", "must start with http"),
        ("https://user:pw@example.com", "credentials"),
        ("https://example.com/path", "origin only"),
        ("https://example.com/?q=1", "query"),
        ("https://example.com/#frag", "fragment"),
        ("https://", "no hostname"),
    ],
)
def test_invalid_origins_are_rejected(value, reason):
    with pytest.raises(ValueError) as excinfo:
        origins.normalize_site_origin(value)
    assert reason in str(excinfo.value).lower(), str(excinfo.value)


def test_production_refuses_loopback_and_plain_http():
    with pytest.raises(ValueError, match="loopback"):
        origins.require_public_origin("http://localhost:3000", environment="production")
    with pytest.raises(ValueError, match="loopback"):
        origins.require_public_origin("https://127.0.0.1:8000", environment="production")
    with pytest.raises(ValueError, match="https"):
        origins.require_public_origin("http://scholara.example", environment="production")


def test_development_may_use_localhost():
    assert origins.require_public_origin("http://localhost:3000", environment="development") == (
        "http://localhost:3000"
    )


# --------------------------------------------------------------- B. model default

def test_model_has_no_localhost_default():
    """The column default is what made a *fresh* install publish localhost."""
    default = SiteSetting.__table__.c.site_url.default
    assert default is not None
    assert "localhost" not in str(default.arg), f"unsafe default: {default.arg}"
    assert default.arg == ""


# --------------------------------------------------------------- C. seed behaviour

@pytest.fixture
def site_row(db):
    """The singleton settings row, restored to its original origin afterwards."""
    row = db.get(SiteSetting, 1)
    assert row is not None, "tests expect a seeded settings row"
    original = row.site_url
    yield row
    again = db.get(SiteSetting, 1)
    if again is not None:
        again.site_url = original
        db.commit()


def test_production_seed_with_a_hostile_origin_fails_closed(site_row, monkeypatch):
    """The original defect: production must never be able to seed localhost."""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "public_site_url", "http://localhost:3000")
    with pytest.raises(RuntimeError, match="refusing to initialise the canonical site URL"):
        seeded_site_origin()


def test_production_seed_with_no_origin_fails_closed(site_row, monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "public_site_url", "")
    with pytest.raises(RuntimeError, match="PUBLIC_SITE_URL"):
        seeded_site_origin()


def test_production_seed_with_a_valid_origin_writes_it(site_row, monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "public_site_url", VALID)
    assert seeded_site_origin() == VALID


def test_development_seed_keeps_local_behaviour(site_row, monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "public_site_url", "http://localhost:3000")
    assert seeded_site_origin() == "http://localhost:3000"


def test_seed_preserves_an_administrators_configured_origin(site_row, db, monkeypatch):
    """Re-seeding must not undo a deliberate admin change."""
    admin_value = "https://custom.scholara.example"
    site_row.site_url = admin_value
    site_row.default_seo_title = "Kept title"
    site_row.organization_type = "NGO"
    db.commit()

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "public_site_url", VALID)

    initialize_site_settings(db)  # same session; must be idempotent
    db.commit()
    db.expire_all()

    reloaded = db.get(SiteSetting, 1)
    assert reloaded.site_url == admin_value, "seed overwrote an administrator's origin"
    assert reloaded.default_seo_title == "Kept title"
    assert reloaded.organization_type == "NGO"


def test_seed_fills_only_an_unconfigured_origin(site_row, db, monkeypatch):
    site_row.site_url = ""
    db.commit()

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "public_site_url", VALID)

    initialize_site_settings(db)
    db.commit()
    db.expire_all()
    assert db.get(SiteSetting, 1).site_url == VALID


def test_seed_is_idempotent_over_repeated_runs(site_row, db, monkeypatch):
    """A second insert used to collide on the primary key."""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "public_site_url", VALID)
    site_row.site_url = VALID
    db.commit()
    for _ in range(3):
        initialize_site_settings(db)
        db.commit()
    db.expire_all()
    assert db.get(SiteSetting, 1).site_url == VALID


# --------------------------------------------------------------- D. fresh install

def test_fresh_install_cannot_produce_a_localhost_canonical(monkeypatch):
    """A genuinely empty database, initialised in production, must not yield localhost."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        monkeypatch.setattr(settings, "environment", "production")
        monkeypatch.setattr(settings, "public_site_url", "http://localhost:3000")
        with pytest.raises(RuntimeError):
            initialize_site_settings(session)
        assert session.get(SiteSetting, 1) is None, "no row may be written from a bad origin"

        monkeypatch.setattr(settings, "public_site_url", VALID)
        row = initialize_site_settings(session)
        session.commit()
        assert row.site_url == VALID
        assert "localhost" not in row.site_url
    finally:
        session.close()


# --------------------------------------------------------------- E. settings API

@pytest.mark.parametrize(
    "hostile",
    [
        "http://localhost:3000",
        "https://127.0.0.1:3000",
        "http://scholara.example",          # plain http in production
        "not-a-url",
        "https://user:pw@example.com",
        "https://example.com/path",
        "https://example.com/?a=1",
        "https://example.com/#f",
    ],
)
def test_admin_api_rejects_hostile_origins_in_production(client, auth, monkeypatch, hostile):
    monkeypatch.setattr(settings, "environment", "production")
    res = client.put(f"{ADMIN}/settings", json={"site_url": hostile}, headers=auth)
    assert res.status_code == 422, f"{hostile!r} was accepted: {res.text[:200]}"


def test_admin_api_accepts_and_audits_a_valid_origin(client, auth, db, monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    res = client.put(f"{ADMIN}/settings", json={"site_url": VALID}, headers=auth)
    assert res.status_code == 200, res.text
    assert "site_url" in res.json()["changed"]

    db.expire_all()
    row = db.get(SiteSetting, 1)
    assert row.site_url == VALID

    from app.models.crm import AuditLog

    entry = (db.query(AuditLog).filter(AuditLog.action == "UPDATE_SETTINGS")
             .order_by(AuditLog.id.desc()).first())
    assert entry is not None
    assert "site_url" in entry.detail.get("fields", [])


def test_admin_api_cannot_smuggle_site_url_through_an_unknown_key(client, auth, monkeypatch):
    """Only the real column name is honoured; a look-alike key is dropped, not applied."""
    monkeypatch.setattr(settings, "environment", "production")
    res = client.put(f"{ADMIN}/settings", json={"seo": {"site_url": "http://localhost:3000"}}, headers=auth)
    assert res.status_code == 200
    assert "site_url" not in res.json()["changed"]


def test_settings_update_requires_admin(client, monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    res = client.put(f"{ADMIN}/settings", json={"site_url": VALID})
    assert res.status_code in (401, 403), res.status_code


# --------------------------------------------------------------- F. production startup gate

def _production_settings(**overrides):
    """A Settings that passes every ordinary production check, so only the value under test
    can make `validate_deployment()` fail."""
    import secrets

    base = dict(
        environment="production",
        cors_origins="https://scholora-6ela.vercel.app",
        secret_key=secrets.token_hex(24),
        assistant_session_secret=secrets.token_hex(24),
        internal_api_token=secrets.token_hex(24),
        database_url="postgresql+psycopg://u:p@h:5432/db?sslmode=require",
        public_site_url=VALID,
    )
    base.update(overrides)
    from app.core.config import Settings

    return Settings(**base)


def test_production_startup_accepts_a_valid_public_site_url():
    _production_settings().validate_deployment()  # must not raise


@pytest.mark.parametrize(
    "value,fragment",
    [
        ("http://localhost:3000", "loopback"),          # the historical default
        ("https://127.0.0.1:3000", "loopback"),
        ("", "not set"),
        ("   ", "not set"),
        ("https://user:secret@example.com", "credentials"),
        ("https://example.com/api/v1", "origin only"),
        ("https://example.com/?x=1", "origin only"),
        ("https://example.com/#f", "origin only"),
        ("http://example.com", "https"),
        ("not-a-url", "http"),
    ],
)
def test_production_startup_refuses_an_unusable_public_site_url(value, fragment):
    """Each refusal must name PUBLIC_SITE_URL, not a downstream CORS symptom.

    Before this check the failure surfaced as "Production CORS origin ... must use https://",
    which sends an operator to the wrong variable and leaves the defect in place.
    """
    settings_under_test = _production_settings(public_site_url=value)
    with pytest.raises(RuntimeError) as excinfo:
        settings_under_test.validate_deployment()
    message = str(excinfo.value)
    assert "PUBLIC_SITE_URL" in message, message
    assert fragment in message.lower(), message


def test_missing_public_site_url_is_reported_as_itself_not_as_cors(monkeypatch):
    """The default value is still localhost; the error must not blame CORS_ORIGINS."""
    settings_under_test = _production_settings()
    settings_under_test.public_site_url = "http://localhost:3000"  # the shipped default
    with pytest.raises(RuntimeError) as excinfo:
        settings_under_test.validate_deployment()
    assert "PUBLIC_SITE_URL" in str(excinfo.value)
    assert "CORS" not in str(excinfo.value)


def test_development_startup_is_not_blocked_by_the_production_gate():
    from app.core.config import Settings

    dev = Settings(environment="development", public_site_url="http://localhost:3000")
    dev.validate_deployment()  # must not raise


# ------------------------------------------------------- G. no hard-coded domain in outbound mail

def test_production_email_links_use_the_configured_origin(monkeypatch):
    from app.services import email_templates

    monkeypatch.setattr(settings, "public_site_url", VALID)
    monkeypatch.setattr(settings, "environment", "production")
    assert email_templates.site_url() == VALID


def test_production_email_links_refuse_a_missing_origin(monkeypatch):
    """The old fallback was the literal https://scholara.com.bd, a domain this repo never
    verifies, and the CLI mail path never runs the startup gate that would catch it."""
    from app.services import email_templates

    monkeypatch.setattr(settings, "environment", "production")
    for bad in ("", "   ", "http://localhost:3000", "http://scholara.example"):
        monkeypatch.setattr(settings, "public_site_url", bad)
        with pytest.raises(ValueError) as excinfo:
            email_templates.site_url()
        assert "PUBLIC_SITE_URL" in str(excinfo.value), (bad, str(excinfo.value))


def test_development_email_links_still_work_without_configuration(monkeypatch):
    from app.services import email_templates

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "public_site_url", "")
    assert email_templates.site_url() == "http://localhost:3000"

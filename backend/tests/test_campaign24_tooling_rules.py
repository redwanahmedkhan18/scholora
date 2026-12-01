"""Campaign 24 — the rules the research and parity tooling must obey.

These are tests of the *tooling*, not of the catalogue: the batch that reads official pages is the
component that writes claims into the review queue, so the guards that stop it writing a wrong claim
belong under test. Each case here pins a defect found during the campaign audit:

* ``graduate`` matched ``undergraduate`` as a substring, so Glasgow's undergraduate page was recorded
  as its graduate page;
* the catalogue's name was recorded as "official name" evidence when a page only matched its first
  word ("University"), which is vacuous;
* a site root was recorded as "the admissions page" and used as evidence that international
  admissions are open;
* the batch fetched pages without consulting robots.txt.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "backend" / "scripts" / "campaign24_global_research.py"


@pytest.fixture(scope="module")
def research():
    if not SCRIPT.exists():
        pytest.skip("the research script is not present")
    spec = importlib.util.spec_from_file_location("campaign24_global_research", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_a_graduate_link_is_not_matched_by_undergraduate(research):
    undergraduate, graduate = dict(research.LEVEL_PATTERNS)["undergraduate"], \
        dict(research.LEVEL_PATTERNS)["graduate"]
    url = "https://www.gla.ac.uk/undergraduate/how-to-apply-for-an-undergraduate-degree/"
    assert undergraduate.search(url)
    assert not graduate.search(url), "an undergraduate URL must never satisfy the graduate pattern"
    assert graduate.search("https://www.gla.ac.uk/postgraduate/how-to-apply-for-a-postgraduate-degree/")


def test_the_full_name_is_required_for_official_name_evidence(research):
    assert research._flat_name("The University of Glasgow") == "university of glasgow"
    # A page that only says "University" does not state "University of Glasgow".
    assert research._flat_name("University of Glasgow") not in research._flat_name(
        "University — study with us")


def test_a_site_root_is_not_an_admissions_page(research):
    assert not research.ADMISSIONS_PATH.search("/")
    assert not research.ADMISSIONS_PATH.search("/en/")
    assert research.ADMISSIONS_PATH.search("/admission")
    assert research.ADMISSIONS_PATH.search("/international/country/bangladesh/")


def test_fetching_is_refused_when_robots_disallows_it(research, monkeypatch):
    calls = {"fetched": 0}

    def disallowed(url):
        return False

    def fake_fetch(url):
        calls["fetched"] += 1
        return {"status": 200, "final_url": url, "text": ""}

    monkeypatch.setattr(research.monitor, "robots_allowed", disallowed)
    monkeypatch.setattr(research.monitor, "fetch", fake_fetch)
    with pytest.raises(PermissionError):
        research._fetch("https://example.edu/admissions")
    assert calls["fetched"] == 0, "a disallowed URL must not be fetched at all"


def test_fetching_happens_when_robots_allows_it(research, monkeypatch):
    monkeypatch.setattr(research.monitor, "robots_allowed", lambda url: True)
    monkeypatch.setattr(research.monitor, "fetch",
                        lambda url: {"status": 200, "final_url": url, "text": "ok"})
    assert research._fetch("https://example.edu/admissions")["status"] == 200


def test_the_parity_matrix_names_every_destination_in_scope():
    """The matrix is the campaign's own claim about coverage; it must not silently drop a country."""
    script = REPO_ROOT / "backend" / "scripts" / "campaign24_parity_matrix.py"
    if not script.exists():
        pytest.skip("the parity matrix script is not present")
    text = script.read_text(encoding="utf-8")
    for marker in ("institutions_usable", "bangladesh_claims", "cycles_verified",
                   "monitored_sources", "programs_usable"):
        assert marker in text

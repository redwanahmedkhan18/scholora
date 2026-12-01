"""Campaign 29 — evidence rules: an honorary-degree page or a degree catalogue is not an admissions route.

Campaign 28's inventory recommended `VERIFIED` for three University of Nicosia claims:

* `/bachelor-degrees/` and `/master-degrees/` — degree catalogues, not routes a student applies through;
* `/honorary-phds/` — an honorary-degree award page, not doctoral admissions.

These tests pin the corrected rules, and keep a genuine admissions page passing.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def inventory():
    return _load("campaign28_review_inventory", "campaign28_review_inventory.py")


@pytest.fixture(scope="module")
def independent():
    return _load("campaign28_independent_evidence_check",
                 "campaign28_independent_evidence_check.py")


def _claim(url: str, field: str):
    return SimpleNamespace(source_url=url, field_name=field, field_value=url)


def _uni(url: str):
    return SimpleNamespace(website=url, source_url=url, name="Example University", id=1)


def _page(url: str, title: str, body: str, heading: str = "") -> dict:
    html = f"<html><head><title>{title}</title></head><body><h1>{heading}</h1><p>{body}</p></body></html>"
    return {"final_url": url, "url": url, "title": title, "heading": heading,
            "body": body, "text": body, "html": html, "status": 200, "robots": True}


HONORARY = "https://www.unic.ac.cy/honorary-phds/"
BACHELOR = "https://www.unic.ac.cy/bachelor-degrees/"
MASTER = "https://www.unic.ac.cy/master-degrees/"


def test_an_honorary_phd_page_is_not_a_doctoral_route(inventory):
    page = _page(HONORARY, "Honorary PhDs | University of Nicosia",
                 "Honorary degrees are awarded to distinguished individuals. Admission by nomination.")
    verdict = inventory._classify(_claim(HONORARY, "admissions_page_doctoral"), _uni(HONORARY), page)
    assert verdict["reading"] == "NOT_AN_ADMISSIONS_ROUTE"
    assert verdict["recommendation"].startswith("WITHDRAW")


def test_a_bachelor_degree_catalogue_is_not_a_route(inventory):
    page = _page(BACHELOR, "Bachelor Degrees | University of Nicosia",
                 "Browse our Bachelor Degrees. Accounting, Law, Psychology. Admission requirements vary.")
    verdict = inventory._classify(_claim(BACHELOR, "admissions_page_undergraduate"), _uni(BACHELOR), page)
    assert verdict["reading"] == "NOT_AN_ADMISSIONS_ROUTE"


def test_a_master_degree_catalogue_is_not_a_route(inventory):
    page = _page(MASTER, "Master Degrees | University of Nicosia",
                 "Browse our Master Degrees. MBA, MSc. Admission requirements vary.")
    verdict = inventory._classify(_claim(MASTER, "admissions_page_graduate"), _uni(MASTER), page)
    assert verdict["reading"] == "NOT_AN_ADMISSIONS_ROUTE"


def test_a_real_admissions_page_on_a_degree_path_still_passes(inventory):
    url = "https://www.example.edu/bachelor-degrees/admissions"
    page = _page(url, "Bachelor Degree Admissions | Example University",
                 "How to apply for a bachelor's degree. Application process and entry requirements.",
                 heading="Bachelor degree admissions")
    verdict = inventory._classify(_claim(url, "admissions_page_undergraduate"), _uni(url), page)
    assert verdict["reading"] == "SUPPORTED"


def test_the_independent_checker_flags_an_honorary_page(independent):
    page = _page(HONORARY, "Honorary PhDs | University of Nicosia",
                 "Honorary degrees are awarded to distinguished individuals.")
    verdict, _reason = independent.classify(_claim(HONORARY, "admissions_page_doctoral"), page, "doctoral")
    assert verdict == "NON_ROUTE_PAGE"

"""Campaign 28 — evidence rules for "is this an admissions route at all", tested on their own.

The first Campaign 28 inventory classified a *progress-report form* and a *research-consortium page* as
supported admissions routes, because both titles carry a level word ("Postgraduate", "Doctoral") and the
site navigation bar links "Admission". A human reviewer following that recommendation would have approved
a non-route. These tests pin the corrected rule and the independent checker's second opinion.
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


def _claim(url: str, field: str = "admissions_page_graduate"):
    return SimpleNamespace(source_url=url, field_name=field, field_value=url)


def _uni(url: str):
    return SimpleNamespace(website=url, source_url=url, name="Example University", id=1)


def _page(url: str, title: str, body: str, heading: str = "") -> dict:
    html = f"<html><head><title>{title}</title></head><body><h1>{heading}</h1><p>{body}</p></body></html>"
    return {"final_url": url, "url": url, "title": title, "heading": heading,
            "body": body, "text": body, "html": html, "status": 200, "robots": True}


CYBERJAYA = "https://cyberjaya.edu.my/forms/postgraduate-by-research-progress-report-2"
NAGOYA = "https://en.nagoya-u.ac.jp/research/organizations/doctoral-education-consortium/"


def test_a_progress_report_form_is_not_an_admissions_route(inventory):
    page = _page(CYBERJAYA, "Postgraduate (By Research) Progress Report | University of Cyberjaya",
                 "Find Programmes Admission Masters PhD & Research Contact")
    verdict = inventory._classify(_claim(CYBERJAYA), _uni(CYBERJAYA), page)
    assert verdict["reading"] == "NOT_AN_ADMISSIONS_ROUTE"
    assert verdict["recommendation"].startswith("WITHDRAW")


def test_a_research_consortium_page_is_not_an_admissions_route(inventory):
    page = _page(NAGOYA, "Doctoral Education Consortium | Research | Nagoya University",
                 "Admissions Academics Research Campus Life News Events")
    verdict = inventory._classify(_claim(NAGOYA, "admissions_page_doctoral"), _uni(NAGOYA), page)
    assert verdict["reading"] == "NOT_AN_ADMISSIONS_ROUTE"
    assert verdict["recommendation"].startswith("WITHDRAW")


def test_a_real_admissions_page_still_passes(inventory):
    url = "https://www.example.edu/admissions/postgraduate"
    page = _page(url, "Postgraduate Admissions | Example University",
                 "How to apply for a master's degree. Application process and entry requirements.",
                 heading="Postgraduate admissions")
    verdict = inventory._classify(_claim(url), _uni(url), page)
    assert verdict["reading"] == "SUPPORTED"


def test_the_independent_checker_flags_a_page_with_no_apply_vocabulary(independent):
    page = _page(CYBERJAYA, "Postgraduate (By Research) Progress Report | University of Cyberjaya",
                 "Find Programmes Admission Masters PhD & Research Contact")
    verdict, _reason = independent.classify(_claim(CYBERJAYA), page, "graduate")
    assert verdict == "NO_APPLY_VOCAB"


def test_the_independent_checker_accepts_an_applying_page(independent):
    url = "https://www.example.edu/admissions/postgraduate"
    page = _page(url, "Postgraduate Admissions | Example University",
                 "How to apply for a master's degree. Application process and entry requirements.",
                 heading="Postgraduate admissions")
    verdict, _reason = independent.classify(_claim(url), page, "graduate")
    assert verdict in ("PAGE_SERVES", "VALUE_PRESENT")

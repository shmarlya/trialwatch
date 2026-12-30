"""The pages for companies (web/for_companies.py): public, linked from the menu, and asking for an email only when
the site names an address."""

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from trialwatch.web import app as web

PAGES = ("/companies", "/companies/results-review", "/companies/ai-assistant")
EMAIL = "hello@test.example"


@pytest.fixture
def contact(monkeypatch):
    monkeypatch.setenv("TRIALWATCH_PRIVACY_NAME", "TrialWatch")
    monkeypatch.setenv("TRIALWATCH_PRIVACY_EMAIL", EMAIL)


@pytest.fixture
def no_contact(monkeypatch):
    monkeypatch.delenv("TRIALWATCH_PRIVACY_NAME", raising=False)
    monkeypatch.delenv("TRIALWATCH_PRIVACY_EMAIL", raising=False)


def button_link(page: str, text: str) -> str:
    """Where the button with this text goes."""
    found = re.search(rf'<a class="button" href="([^"]+)">{text}</a>', page)
    assert found is not None, text
    return found.group(1).replace("&amp;", "&")


def test_the_pages_are_public_and_link_to_each_other(app_conn, contact):
    public = TestClient(web.app)
    for address in PAGES:
        response = public.get(address)
        assert response.status_code == 200, address
        assert '<a href="/companies" aria-current="page">For companies</a>' in response.text, address
        assert f'<a href="{address}" class="on" aria-current="page">' in response.text, address
        assert '<meta name="description" content="' in response.text, address
        for other in PAGES:
            assert f'href="{other}"' in response.text, (address, other)


def test_a_company_looks_up_its_trials_among_the_checked_ones(app_conn, contact):
    page = TestClient(web.app).get("/companies").text
    assert '<form class="col" method="get" action="/checked" role="search">' in page and 'name="q"' in page
    # nothing is checked in the tests' database: no count rather than a zero
    assert "We have checked" not in page


@pytest.mark.parametrize(
    ("address", "text", "subject"),
    [
        ("/companies/results-review", "Ask for a free check", "Free check of our returned results"),
        ("/companies/ai-assistant", "Ask for a key", "A key for our AI assistant"),
    ],
)
def test_a_button_opens_an_email_with_its_subject_and_first_lines(contact, address, text, subject):
    page = TestClient(web.app).get(address).text
    link = urlsplit(button_link(page, text))
    fields = parse_qs(link.query)
    assert (link.scheme, link.path) == ("mailto", EMAIL)
    assert fields["subject"] == [subject] and "\n" in fields["body"][0]


def test_without_an_address_the_pages_ask_for_no_email(app_conn, no_contact):
    for address in PAGES:
        response = TestClient(web.app).get(address)
        assert response.status_code == 200 and "mailto:" not in response.text, address


def test_the_review_says_that_it_is_a_test_that_can_fail_and_takes_nothing_private(contact):
    page = " ".join(TestClient(web.app).get("/companies/results-review").text.split())
    condition = (
        "This is a test, and it can fail. We may miss problems or get something wrong, and the reviewers may send your "
        "results back again. You decide what to change, and you stay responsible for what you send."
    )
    assert condition in page
    assert "please don't send unpublished documents" in page
    assert "An invented example. It is not from a real trial." in page

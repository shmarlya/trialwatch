"""The second try (checks/second_try.py): what the page text leaves undecided is asked once more with the
PDF pages, and an answer counts when the page's text or OCR of its picture holds its quote."""

import io

import anthropic
import pypdf
import pytest
from conftest import default_settings
from test_evidence import (
    APPENDIX,
    GOOD,
    PROMPT,
    FakeClient,
    answer,
    api_error,
    good_but,
    pages_with,
    readable,
    rules_trace,
    seed,
    steps_named,
)

from trialwatch.checks import evidence as ev
from trialwatch.checks import second_try
from trialwatch.trials import ocr

UNSURE = answer("endpoint:12", found="dont_know", kind="other", note="the table is garbled")


def fake_cut(content, page_numbers):
    """The fake PDFs have no pages to cut: what would be cut, as bytes."""
    return f"%PDF pages {page_numbers}".encode()


@pytest.fixture
def cuts(monkeypatch):
    monkeypatch.setattr(second_try, "cut_pages", fake_cut)
    monkeypatch.setattr(ocr, "ocr_available", no_ocr)


def no_ocr():
    return False


def has_ocr():
    return True


def label_of(conn, run_id):
    return conn.execute("SELECT label FROM checks.judgement WHERE run_id = %s", (run_id,)).fetchone()[0]


def test_what_stays_undecided_is_asked_once_more_with_the_pdf_pages(conn, cuts):
    trial = seed(conn, pages_with(readable(["Colorectal transit time: 31.4 hours vs 35.0 hours."])))
    seen = answer("endpoint:12", quote="31.4 hours vs 35.0 hours", page=6)
    client = FakeClient(good_but([UNSURE]), [seen])
    summary = ev.run(conn, client, [trial], default_settings(), PROMPT)
    assert len(client.requests) == 2
    blocks = client.requests[1]["messages"][0]["content"]
    assert [block["type"] for block in blocks] == ["document", "text"]
    # only the open question is asked again
    assert "endpoint:12" in blocks[1]["text"] and "endpoint:11" not in blocks[1]["text"]
    assert rules_trace(conn, summary.run_id)["endpoint:12"]["rule"] == "verified numeric result"
    assert label_of(conn, summary.run_id) == "full"
    # the trace says which pages were cut out, and keeps no bytes
    call = steps_named(conn, summary.run_id, "call")[1]
    source = call["request"]["messages"][0]["content"][0]["source"]
    assert source["pages"] == [1, 2, 3, 4, 5, 6] and "data" not in source
    assert steps_named(conn, summary.run_id, "second_try")[0]["questions"] == ["endpoint:12"]


def test_nothing_is_asked_again_when_all_is_decided_or_the_setup_says_no(conn, cuts):
    trial = seed(conn)
    decided = FakeClient(GOOD)
    ev.run(conn, decided, [trial], default_settings(), PROMPT)
    assert len(decided.requests) == 1
    # a stage that never started is a person's to judge, whatever the page looks like
    never_started = answer(
        "endpoint:12", quote="Colorectal transit time was not analysed", page=4, kind="not_conducted"
    )
    open_kind = FakeClient(good_but([never_started]))
    ev.run(conn, open_kind, [trial], default_settings(), PROMPT)
    assert len(open_kind.requests) == 1
    switched_off = FakeClient(good_but([UNSURE]))
    ev.run(conn, switched_off, [trial], default_settings({"second_try_pages": 0}), PROMPT)
    assert len(switched_off.requests) == 1


def test_a_long_trial_shows_the_cited_page_its_neighbours_and_the_best_pages(conn, cuts):
    trial = seed(conn, pages_with(APPENDIX))
    few = default_settings({"second_try_pages": 4, "top_k": 1})
    wrong = answer("endpoint:12", quote="a passage that is nowhere on it", page=9)
    # the third page of the cut PDF is the document's page 9
    seen = answer("endpoint:12", quote="Appendix 9: listings", page=3)
    client = FakeClient(good_but([wrong]), [seen])
    summary = ev.run(conn, client, [trial], few, PROMPT)
    shown = [ref["page"] for ref in steps_named(conn, summary.run_id, "second_try")[0]["pages"]]
    assert shown == [3, 8, 9, 10]
    page_no, pages = conn.execute(
        "SELECT page_no, pages FROM checks.answer WHERE run_id = %s AND key = 'endpoint:12'", (summary.run_id,)
    ).fetchone()
    assert page_no == 9 and [ref["page"] for ref in pages] == shown

    # not found on some of the pages is never "not reported"
    client = FakeClient(good_but([UNSURE]), [answer("endpoint:12", found=False, kind="other")])
    summary = ev.run(conn, client, [trial], few, PROMPT)
    assert label_of(conn, summary.run_id) == "undecided"


def test_not_found_on_every_page_of_the_pdf_means_not_reported(conn, cuts):
    trial = seed(conn)
    client = FakeClient(good_but([UNSURE]), [answer("endpoint:12", found=False, kind="other")])
    summary = ev.run(conn, client, [trial], default_settings(), PROMPT)
    assert rules_trace(conn, summary.run_id)["endpoint:12"]["rule"] == "not found in the whole document"
    assert label_of(conn, summary.run_id) == "not full"


def test_a_quote_only_in_the_pages_picture_counts_when_ocr_reads_it_too(conn, cuts, monkeypatch):
    trial = seed(conn, pages_with(readable(["Colorectal transit time, end point values"])))
    seen = answer("endpoint:12", quote="mean 31.4 hours (SD 4.2) vs 35.0", page=6)

    monkeypatch.setattr(ocr, "ocr_available", has_ocr)
    monkeypatch.setattr(ocr, "read_page", reads_the_table)
    summary = ev.run(conn, FakeClient(good_but([UNSURE]), [seen]), [trial], default_settings(), PROMPT)
    rule = rules_trace(conn, summary.run_id)["endpoint:12"]["rule"]
    assert rule == "verified numeric result, read from the page's picture"
    assert label_of(conn, summary.run_id) == "full"

    # OCR reads other numbers: two readers disagree, so a person looks
    monkeypatch.setattr(ocr, "read_page", reads_something_else)
    summary = ev.run(conn, FakeClient(good_but([UNSURE]), [seen]), [trial], default_settings(), PROMPT)
    assert rules_trace(conn, summary.run_id)["endpoint:12"]["rule"] == "the model doesn't know"
    assert label_of(conn, summary.run_id) == "undecided"


def reads_the_table(content, page_no, languages):
    assert page_no == 6
    return "Colorectal transit time\nmean 31.4 hours (SD 4.2) vs 35.0"


def reads_something_else(content, page_no, languages):
    return "Colorectal transit time\nmean 37.4 hours (SD 4.2) vs 35.0"


def test_a_passage_one_look_found_and_the_other_did_not_is_for_a_person(conn, cuts):
    trial = seed(conn)
    wrong = answer("endpoint:12", quote="a passage that is nowhere on it", page=4)
    not_found = answer("endpoint:12", found=False, kind="other")
    summary = ev.run(conn, FakeClient(good_but([wrong]), [not_found]), [trial], default_settings(), PROMPT)
    assert rules_trace(conn, summary.run_id)["endpoint:12"]["rule"] == "quote not on the cited page"
    assert label_of(conn, summary.run_id) == "undecided"


def test_a_second_try_that_fails_leaves_the_first_answers(conn, cuts):
    trial = seed(conn)
    client = FakeClient(good_but([UNSURE]), api_error(anthropic.InternalServerError, "overloaded"))
    summary = ev.run(conn, client, [trial], default_settings(), PROMPT)
    assert summary.failed == {}
    assert label_of(conn, summary.run_id) == "undecided"


def test_a_file_whose_pages_cannot_be_cut_is_not_sent(conn):
    trial = seed(conn)
    client = FakeClient(good_but([UNSURE]))
    summary = ev.run(conn, client, [trial], default_settings(), PROMPT)
    # the fake file is no real PDF
    assert len(client.requests) == 1
    assert label_of(conn, summary.run_id) == "undecided"


def test_cut_pages_keeps_the_chosen_pages_and_always_gives_the_same_bytes():
    writer = pypdf.PdfWriter()
    for width in (100, 200, 300, 400):
        writer.add_blank_page(width=width, height=500)
    whole = io.BytesIO()
    writer.write(whole)
    cut = second_try.cut_pages(whole.getvalue(), [2, 4])
    widths = [int(page.mediabox.width) for page in pypdf.PdfReader(io.BytesIO(cut)).pages]
    assert widths == [200, 400]
    # a batch's answer is found again by its request, so the request must not change
    assert second_try.cut_pages(whole.getvalue(), [2, 4]) == cut


def test_a_batched_second_try_is_a_round_of_its_own(conn, cuts):
    trial = seed(conn, pages_with(readable(["Colorectal transit time: 31.4 hours vs 35.0 hours."])))
    seen = answer("endpoint:12", quote="31.4 hours vs 35.0 hours", page=6)
    client = FakeClient(good_but([UNSURE]), [seen])
    state = {}
    rounds = 0
    outcome = None
    while not isinstance(outcome, ev.RunSummary):
        outcome = ev.run_batched(conn, client, [trial], default_settings(), state, PROMPT)
        rounds += 1
    # one batch with the page text, one with the PDF pages, then the judgement
    assert rounds == 3 and len(client.batches.sent) == 2
    assert outcome.labels == {"full": 1}
    calls = conn.execute(
        "SELECT call_number FROM core.llm_call WHERE check_run_id = %s ORDER BY id", (outcome.run_id,)
    ).fetchall()
    assert calls == [(1,), (3,)]

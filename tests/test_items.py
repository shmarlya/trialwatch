"""The 24 items of Annex IV on the public pages: the report (web/items.py, db/items.py) and the trial page's
section, from judgements made with the setup's own rules (checks/requirement_sets/annex-iv.json)."""

import pytest
from conftest import default_settings
from fastapi.testclient import TestClient
from test_evidence import CT, FakeClient, answer, readable, seed
from test_publication import finish, judged

from trialwatch.checks import evidence as ev
from trialwatch.checks import requirements
from trialwatch.checks.prompts import load_prompt
from trialwatch.db import checks as checks_db
from trialwatch.db import core
from trialwatch.db import items as items_db
from trialwatch.web import app as web

ANNEX = requirements.load("annex-iv")
SECOND = "2023-500098-11-00"
THIRD = "2023-500097-11-00"
FOURTH = "2023-500096-11-00"
COUNT = "24 participants were randomised"
NOBODY = "0 participants were enrolled"
# Every trial's PDF is the same fake file, so one text answers for them all
PAGES = readable(["Results", f"{COUNT}. In the other trial, {NOBODY}."])


def judged_items(conn, trial, lacking=(), recruited=COUNT):
    """A finished run that asked the trial for the 24 items: every question answered with a quote on page 2,
    except those `lacking`, which the document does not answer."""
    answers = []
    for question in ev.preview_trial(conn, trial, ANNEX)[0]:
        if question.key in lacking:
            answers.append(answer(question.key, found=False, kind="other", note="not in the summary"))
        elif question.key == "B1:recruited":
            answers.append(answer(question.key, quote=recruited, page=2))
        else:
            answers.append(answer(question.key, quote=COUNT, page=2))
    settings = default_settings({"requirements": "annex-iv", "second_try_pages": 0})
    prompt = load_prompt("evidence")
    run_id = checks_db.start_run(
        conn,
        model="claude-test",
        effort="low",
        prompt=prompt.name,
        prompt_sha256=prompt.sha256,
        prompt_text=prompt.text,
        requirements=ANNEX.name,
        requirements_sha256=ANNEX.sha256,
        requirements_text=ANNEX.text,
        params={},
    )
    result = ev.check_trial(conn, FakeClient(answers), run_id, trial, settings, prompt, ANNEX)
    assert result.error is None
    finish(conn, run_id)
    return run_id


@pytest.fixture
def trials(app_conn):
    """Three checked trials: complete in Spain, two incomplete ones (Spain and Belgium; Belgium)."""
    ids = []
    for number in (CT, SECOND, THIRD):
        ids.append(seed(app_conn, ct_number=number, pages=PAGES))
    core.act_as(app_conn, "test-person")
    core.set_trial_locations(app_conn, ids[0], "ctis", [core.Location("Spain", "Madrid"), core.Location("Spain")])
    core.set_trial_locations(
        app_conn, ids[1], "ctis", [core.Location("Spain"), core.Location("Belgium"), core.Location("Canada")]
    )
    core.set_trial_locations(app_conn, ids[2], "ctis", [core.Location("Belgium")])
    judged_items(app_conn, ids[0])
    judged_items(app_conn, ids[1], lacking=("F4", "A5:analysis_date"))
    judged_items(app_conn, ids[2], lacking=("F4",))
    return ids


def test_the_items_are_counted_over_every_trial_and_in_one_country(app_conn, trials):
    total = items_db.totals(app_conn, "annex-iv")
    assert (total.full, total.not_full, total.undecided, total.total, total.nobody) == (1, 2, 0, 3, 0)
    counts = {}
    for row in items_db.item_counts(app_conn, "annex-iv"):
        counts[row.code] = row
    assert list(counts) == list(ANNEX.parts)
    assert (counts["F4"].missing, counts["F4"].reported, round(counts["F4"].lacking)) == (2, 1, 67)
    assert (counts["A5"].partly, counts["A5"].missing, round(counts["A5"].lacking)) == (1, 0, 33)
    # no secondary end point is registered: the item applies to none of them, so it has no share
    assert counts["D3"].not_applicable == 3 and counts["D3"].lacking is None
    # a trial counts once in each country it runs in
    by_country = {}
    for row in items_db.by_country(app_conn, "annex-iv"):
        by_country[row.name] = (row.full, row.not_full, row.total)
    assert by_country == {"Spain": (1, 1, 2), "Belgium": (0, 2, 2), "Canada": (0, 1, 1)}
    assert items_db.totals(app_conn, "annex-iv", country="spain").total == 2
    in_spain = [row for row in items_db.item_counts(app_conn, "annex-iv", country="Spain") if row.code == "F4"]
    assert (in_spain[0].missing, in_spain[0].reported) == (1, 1)


def test_a_newer_judgement_replaces_the_older_and_a_withdrawn_one_is_left_out(app_conn, trials):
    run_id = judged_items(app_conn, trials[2])
    assert items_db.totals(app_conn, "annex-iv").full == 2
    checks_db.withdraw_judgement(app_conn, run_id, trials[2], "test")
    total = items_db.totals(app_conn, "annex-iv")
    assert (total.full, total.total) == (1, 2)


def test_a_trial_in_which_nobody_took_part_is_in_no_share(app_conn, trials):
    empty = seed(app_conn, ct_number=FOURTH, pages=PAGES)
    judged_items(app_conn, empty, lacking=("F4", "E4"), recruited=NOBODY)
    total = items_db.totals(app_conn, "annex-iv")
    assert (total.total, total.nobody) == (3, 1)
    assert sum(row.missing for row in items_db.item_counts(app_conn, "annex-iv") if row.code == "F4") == 2
    assert items_db.trial_count(app_conn, "annex-iv", item="F4") == 2
    public = TestClient(web.app)
    assert "In 1 more, nobody took part" in public.get("/reports/items").text
    page = public.get(f"/trials/{empty}").text
    assert "none is held against the trial" in page and "items that apply are reported" not in page
    # what it lacks is not listed as missing
    assert "Missing:" not in page


def test_the_report_shows_what_is_missing_most_often_and_what_each_trial_lacks(app_conn, trials):
    public = TestClient(web.app)
    page = public.get("/reports/items").text
    assert "33%" in page and "<b>67%</b>" in page
    # the law's own countries only: the trial also runs in Canada
    assert ">Belgium</a>" in page and "Canada" not in page
    # the item lacking most often comes first
    assert page.index(">F4</a>") < page.index(">A5</a>") < page.index(">A1</a>")
    assert f'<a href="/trials/{trials[1]}#items">{SECOND}</a>' in page
    assert '<a href="/reports/items" class="on" aria-current="page">The 24 items</a>' in page
    # one country, and the trials that lack one item there
    spain = public.get("/reports/items", params={"country": "spain", "item": "A5"}).text
    assert "The 24 items in Spain" in spain and SECOND in spain and THIRD not in spain and CT not in spain
    complete = public.get("/reports/items", params={"result": "complete"}).text
    assert CT in complete and SECOND not in complete
    # filters that name nothing are not applied, and any page number is answered
    odd = public.get("/reports/items", params={"country": "Atlantis", "item": "Z9", "result": "x", "page": 10**12})
    assert odd.status_code == 200 and "No trials match" in odd.text


def test_the_report_without_any_judgement_says_so(app_conn):
    page = TestClient(web.app).get("/reports/items")
    assert page.status_code == 200 and "No summary has been checked for the 24 items yet" in page.text


def test_the_trial_page_shows_each_item_beside_the_check_of_its_results(app_conn, trials):
    public = TestClient(web.app)
    results_run = judged(app_conn, trials[1], label="not full")
    items_run = judged_items(app_conn, trials[1], lacking=("F4", "A5:analysis_date"))
    page = public.get(f"/trials/{trials[1]}").text
    # 24 items, D3 does not apply: A5 and F4 are lacking
    assert "21 of the 23 items that apply are reported in full" in page
    assert "Missing: What is the date of the analysis these results come from?" in page
    assert "Missing: Does the sponsor declare that the information in the document is accurate?" in page
    assert "“24 participants were randomised”" in page and "not in the summary" in page
    # the newer run of the items does not take the place of the results check below it
    assert f'Run <a href="/runs/{results_run}">{results_run}</a>' in page
    # its own trace is a click away
    assert f'href="/trials/{trials[1]}?run={items_run}"' in page
    trace = public.get(f"/trials/{trials[1]}", params={"run": items_run}).text
    assert f'Run <a href="/runs/{items_run}">{items_run}</a>' in trace


def test_a_quote_read_from_the_page_s_picture_says_so(app_conn, trials):
    page = TestClient(web.app).get(f"/trials/{trials[0]}").text
    assert "read from the page's picture" not in page
    app_conn.execute(
        "UPDATE checks.step SET data = jsonb_set(data, '{trace,C1,rule}', to_jsonb(%s::text))"
        " WHERE trial_id = %s AND name = 'rules'",
        ("verified numeric result" + requirements.FROM_PICTURE, trials[0]),
    )
    page = TestClient(web.app).get(f"/trials/{trials[0]}").text
    assert page.count("(read from the page's picture)") == 1


def test_a_trial_without_the_items_has_no_section_for_them(app_conn):
    trial = seed(app_conn)
    judged(app_conn, trial)
    assert "The 24 items of Annex IV" not in TestClient(web.app).get(f"/trials/{trial}").text

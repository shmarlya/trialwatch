"""How many trials each page counts (db/numbers.py, numbers.html): every trial, recruiting now, with a results
document, checked; per source and in all, with the same numbers the pages themselves show."""

import re

from fastapi.testclient import TestClient
from test_home_charts import checked_trials
from test_search_web import trials  # noqa: F401 (a fixture)

from conftest import signed_in_client

from trialwatch.db import numbers as numbers_db
from trialwatch.db import overview
from trialwatch.db import search as search_db
from trialwatch.web import app as web

SET = "eu-ctr-results"


def by_source(rows):
    found = {}
    for row in rows:
        found[row.source] = (row.trials, row.recruiting, row.with_results, row.checked)
    return found


def test_checked_trials_count_as_the_checked_page_does(app_conn):
    checked_trials(app_conn)
    rows = numbers_db.trial_numbers(app_conn, SET)
    total = rows[-1]
    assert total.source is None
    # the withdrawn one is still listed on the checked page, marked, so it counts
    assert total.checked == overview.published_trial_count(app_conn, SET) == 4
    assert total.trials == overview.trial_count(app_conn) == 4
    assert total.with_results == 4 and total.recruiting == 0
    assert by_source(rows)["ctis"] == (4, 0, 4, 4)
    # another requirement set checked nothing
    assert numbers_db.trial_numbers(app_conn, "another-set")[-1].checked == 0


def test_recruiting_trials_count_as_search_does(trials, app_conn):  # noqa: F811
    total = numbers_db.trial_numbers(app_conn, SET)[-1]
    # four trials, the ended one not recruiting; none has results yet
    assert (total.trials, total.recruiting, total.with_results, total.checked) == (4, 3, 0, 0)
    assert total.recruiting == search_db.recruiting_count(app_conn)


def test_each_page_shows_the_card_with_its_own_row_marked(app_conn):
    checked_trials(app_conn)
    public = TestClient(web.app)
    home = public.get("/").text
    assert "Why the numbers differ" in home and '<details class="panel table-legend trial-numbers" open>' in home
    staff = signed_in_client(app_conn, "admin")
    pages = (
        ("/checked", "Checked", public),
        ("/find", "Recruiting now", public),
        ("/trials", "Trials we follow", staff),
    )
    for path, row, client in pages:
        page = client.get(path).text
        assert "Why the numbers differ" in page, path
        here = re.search(r'<tr aria-current="true" class="here">\s*<th scope="row">([^<]+)', page)
        assert here is not None and here.group(1).strip() == row, path
    # the trials page is staff's: the public's card names the row without a link to it
    assert '<a href="/trials">Trials we follow</a>' not in home
    assert '<a href="/trials">Trials we follow</a>' in staff.get("/checked").text
    # one source: no "All sources" column
    assert "All sources" not in home
    assert "4 trials followed · 0 recruiting · 4 checked" in home

"""Reference data patient search needs (db/reference.py, jobs/reference.py): a database without GeoNames
or MeSH gets a job that loads them when the worker starts; until then the staff see a warning on every
page and the public a note on the search page. Production went without both in 2026-11, and "Paris" found
one trial of the 991 recruiting near it."""

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from places import LOADED, write_files
from recruiting_trials import VILLEJUIF, ManyCtis, listing, record
from test_jobs import line_texts
from test_search_web import shown
from test_sources_ctis import transfer
from vocabulary import write_mesh

from conftest import signed_in_client
from trialwatch.db import core
from trialwatch.db import jobs as jobs_db
from trialwatch.db import reference as reference_db
from trialwatch.geo import load as geo_loading
from trialwatch.jobs import reference, tasks, worker
from trialwatch.sources import ctis
from trialwatch.trials import ingest
from trialwatch.vocab import load as vocab_loading
from trialwatch.web import app as web

NEAR_PARIS = "2026-500021-11-00"


class GeonamesFromFiles:
    """GeoNames from the test's files instead of downloaded (reference.load_geonames)."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.calls = 0

    def __call__(self, conn, ctx):
        self.calls += 1
        return geo_loading.load(conn, LOADED, write_files(self.folder), progress=ctx.add)


class MeshFromFile:
    """MeSH from the test's file instead of downloaded (reference.load_mesh)."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.calls = 0

    def __call__(self, conn, ctx):
        self.calls += 1
        return vocab_loading.load_mesh(conn, None, write_mesh(self.folder), progress=ctx.add)


def queue_reference(conn):
    """What the worker does when it starts."""
    return reference.queue_if_missing(conn, tasks.TASKS["reference"].max_attempts)


@pytest.fixture(autouse=True)
def as_trialwatch(app_conn):
    """The worker's queue acts as TrialWatch itself."""
    core.act_as(app_conn, "trialwatch", "process")


@pytest.fixture
def from_files(monkeypatch, tmp_path):
    places_folder = tmp_path / "geonames"
    places_folder.mkdir()
    mesh_folder = tmp_path / "mesh"
    mesh_folder.mkdir()
    geonames = GeonamesFromFiles(places_folder)
    mesh = MeshFromFile(mesh_folder)
    monkeypatch.setattr(reference, "load_geonames", geonames)
    monkeypatch.setattr(reference, "load_mesh", mesh)
    return geonames, mesh


@pytest.fixture
def trial_near_paris(app_conn):
    """A recruiting trial with its one site in Villejuif, transferred before any reference data."""
    records = {NEAR_PARIS: record(NEAR_PARIS, sites=(VILLEJUIF,), title="Semaglutide in type 2 diabetes")}
    fake = ManyCtis(records, [listing(NEAR_PARIS)])
    ingest.sync_list(app_conn, core.registered_source(app_conn, "ctis"), ctis.CtisAdapter(fake))
    result = transfer(app_conn, fake, keys=[NEAR_PARIS])
    assert result.failed == {}, result.failed
    return NEAR_PARIS


def test_a_new_database_misses_both(app_conn):
    assert reference_db.missing(app_conn) == [reference_db.GEONAMES, reference_db.MESH]


def test_the_worker_queues_one_job_for_what_is_missing(app_conn):
    job_id = queue_reference(app_conn)
    assert job_id is not None
    job = jobs_db.job(app_conn, job_id)
    assert job.kind == "reference" and job.automatic and job.status == "queued"
    # a second start while it is open queues nothing more
    assert queue_reference(app_conn) is None
    assert worker.queue_missing_reference() is None


def test_the_job_loads_what_is_missing_and_search_reads_places_again(app_conn, from_files, trial_near_paris):
    geonames, mesh = from_files
    public = TestClient(web.app)
    # without GeoNames, "Paris" is a word no trial has: the trial is found only by any of the words, as in
    # production, and the page says place search is off
    before = public.get("/find", params={"q": "diabetes Paris"}).text
    assert "No trial has all these words" in before and "near Paris" not in before
    assert "Searching by place is not available" in before

    job_id = queue_reference(app_conn)
    assert worker.run(once=True) == 1

    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    assert job.result["missing"] == [reference_db.GEONAMES, reference_db.MESH]
    assert job.result["geocoded"] >= 1 and job.result["documents"] >= 1
    assert reference_db.missing(app_conn) == [] and reference_db.unfinished(app_conn) == []
    assert any(line.startswith("geocoded ") for line in line_texts(app_conn, job_id))
    after = public.get("/find", params={"q": "diabetes Paris"}).text
    assert shown(after, keys=(NEAR_PARIS,)) == {trial_near_paris}
    assert "near Paris, France" in after and "No trial has all these words" not in after
    assert "Searching by place is not available" not in after

    # nothing missing any more: no job, and a job queued anyway loads nothing again
    assert queue_reference(app_conn) is None
    again = jobs_db.enqueue(app_conn, "reference", {}, max_attempts=tasks.TASKS["reference"].max_attempts)
    assert worker.run(once=True) == 1
    assert jobs_db.job(app_conn, again).status == "succeeded"
    assert geonames.calls == 1 and mesh.calls == 1


def test_only_what_is_missing_is_loaded(app_conn, from_files, tmp_path):
    geonames, mesh = from_files
    folder = tmp_path / "already"
    folder.mkdir()
    geo_loading.load(app_conn, LOADED, write_files(folder))
    assert reference_db.missing(app_conn) == [reference_db.MESH]
    queue_reference(app_conn)
    assert worker.run(once=True) == 1
    assert geonames.calls == 0 and mesh.calls == 1


def test_a_rebuild_left_half_done_is_finished_by_the_next_job(app_conn, from_files, tmp_path, trial_near_paris):
    """MeSH loaded, and the worker stopped before every search document was built again: MeSH is there,
    so nothing is missing, but the documents lack its concepts until a job builds them."""
    geonames, mesh = from_files
    folder = tmp_path / "already"
    folder.mkdir()
    geo_loading.load(app_conn, LOADED, write_files(folder))
    geo_loading.geocode_missing(app_conn)
    vocab_loading.load_mesh(app_conn, None, write_mesh(folder))
    assert reference_db.missing(app_conn) == []
    assert reference_db.unfinished(app_conn) == [reference_db.REINDEX]

    job_id = queue_reference(app_conn)
    assert job_id is not None
    assert worker.run(once=True) == 1
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    assert job.result["documents"] >= 1 and "mesh" not in job.result
    assert geonames.calls == 0 and mesh.calls == 0
    assert reference_db.unfinished(app_conn) == []
    assert queue_reference(app_conn) is None


def test_sites_left_to_find_are_found_by_the_next_job(app_conn, from_files, tmp_path, trial_near_paris):
    """GeoNames loaded, and the worker stopped before every site was looked for in it."""
    geonames, mesh = from_files
    folder = tmp_path / "already"
    folder.mkdir()
    geo_loading.load(app_conn, LOADED, write_files(folder))
    assert reference_db.GEOCODING in reference_db.unfinished(app_conn)

    job_id = queue_reference(app_conn)
    assert worker.run(once=True) == 1
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    assert job.result["geocoded"] >= 1 and "geonames" not in job.result
    assert geonames.calls == 0 and mesh.calls == 1
    assert reference_db.to_do(app_conn) == []


def test_a_download_that_fails_is_tried_again_later(app_conn, monkeypatch):
    monkeypatch.setattr(reference, "load_geonames", unreachable)
    job_id = queue_reference(app_conn)
    worker.run(once=True)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "queued" and "ConnectError" in job.last_error


def unreachable(conn, ctx):
    raise httpx.ConnectError("download.geonames.org could not be reached")


def test_staff_see_what_is_missing_on_every_page_and_the_public_do_not(app_conn):
    staff = signed_in_client(app_conn, "admin")
    page = staff.get("/admin/jobs").text
    assert "GeoNames is not loaded" in page and "trialwatch geo load" in page
    assert "MeSH is not loaded" in page and "trialwatch vocab load" in page
    public = TestClient(web.app).get("/").text
    assert "is not loaded" not in public


def test_the_public_note_shows_only_on_a_search(app_conn):
    public = TestClient(web.app)
    assert "Searching by place is not available" not in public.get("/find").text
    assert "Searching by place is not available" in public.get("/find", params={"q": "asthma"}).text


def test_the_web_server_says_in_its_log_what_is_missing(app_conn, caplog):
    with caplog.at_level("WARNING", logger="trialwatch.web"):
        web.warn_missing_reference()
    assert "geonames is not loaded" in caplog.text and "trialwatch geo load" in caplog.text
    assert "mesh is not loaded" in caplog.text

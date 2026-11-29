"""Loading the reference data patient search reads (ADR-008) and no source gives, as a job of kind
reference: GeoNames, then where every trial site is; MeSH, then every search document again. It loads only
what is missing (db/reference.py), so a job queued twice does nothing the second time.

The worker queues one when it starts and something is missing (queue_if_missing): a new database, or one
where nobody ran `trialwatch geo load` and `trialwatch vocab load` after the first deploy, as production
went without them in 2026-11. Until it has run, the staff see a warning on every page and the public a
note on the search page. The files are downloaded (GeoNames, NLM), so an outage there fails the attempt
and it is tried again later, like any job.
"""

import logging

import psycopg

from trialwatch import config
from trialwatch.db import jobs as jobs_db
from trialwatch.db import reference as reference_db
from trialwatch.geo import load as geo_loading
from trialwatch.jobs import PRIORITY_PERSON
from trialwatch.jobs.steps import Context, Outcome
from trialwatch.search import index as search_index
from trialwatch.vocab import load as vocab_loading

KIND = "reference"

log = logging.getLogger("trialwatch.worker")


def queue_if_missing(queue: psycopg.Connection, max_attempts: int) -> int | None:
    """Queue a reference job when some reference data is missing and none is open yet; returns its id.
    Ahead of TrialWatch's other jobs: a refresh's transfers geocode the sites they store only once
    GeoNames is there."""
    missing = reference_db.missing(queue)
    if not missing:
        return None
    open_job = jobs_db.open_automatic_job(queue, KIND)
    if open_job is not None:
        log.warning("reference data missing (%s): job %s will load it", ", ".join(missing), open_job)
        return None
    job_id = jobs_db.enqueue(queue, KIND, {}, max_attempts=max_attempts, automatic=True, priority=PRIORITY_PERSON)
    log.warning("reference data missing (%s): job %s queued to load it", ", ".join(missing), job_id)
    return job_id


def load_geonames(conn: psycopg.Connection, ctx: Context) -> geo_loading.LoadSummary:
    """GeoNames for the countries patient search covers, downloaded (tests replace this)."""
    return geo_loading.load(conn, config.gazetteer_countries(), None, progress=ctx.add)


def load_mesh(conn: psycopg.Connection, ctx: Context) -> vocab_loading.LoadSummary:
    """This year's MeSH, else last year's, downloaded (tests replace this)."""
    return vocab_loading.load_mesh(conn, None, None, progress=ctx.add)


def run_reference(ctx: Context, conn: psycopg.Connection, params: dict) -> Outcome:
    missing = reference_db.missing(conn)
    result = {"missing": missing}
    if not missing:
        ctx.add("GeoNames and MeSH are loaded: nothing to do")
        return Outcome(result)
    if reference_db.GEONAMES in missing:
        ctx.add("— GeoNames")
        loaded = load_geonames(conn, ctx)
        ctx.add(
            f"geo load run {loaded.run_id}: {loaded.countries} countries, {loaded.places:,} places, "
            f"{loaded.postcodes:,} postal codes"
        )
        geocoded = geo_loading.geocode_missing(conn, progress=ctx.add)
        ctx.add(f"geocoded {geocoded.addresses:,} site addresses")
        result["geonames"] = {
            "load": loaded.run_id,
            "places": loaded.places,
            "postcodes": loaded.postcodes,
            "geocoded": geocoded.addresses,
        }
    if ctx.should_stop():
        return Outcome(result)
    if reference_db.MESH in missing:
        ctx.add("— MeSH")
        loaded = load_mesh(conn, ctx)
        ctx.add(f"vocab load run {loaded.run_id}: MeSH {loaded.version}, {loaded.descriptors:,} descriptors")
        # the concepts a trial's conditions name are part of its search document
        rebuilt = search_index.rebuild_all(conn, force=True, progress=ctx.add)
        ctx.add(f"rebuilt {rebuilt.built:,} search documents")
        result["mesh"] = {
            "load": loaded.run_id,
            "version": loaded.version,
            "descriptors": loaded.descriptors,
            "documents": rebuilt.built,
        }
    return Outcome(result)

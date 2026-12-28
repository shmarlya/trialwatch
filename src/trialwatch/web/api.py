"""Two addresses that answer programs with JSON instead of a page (ADR-015): the trials that recruit now
(/api/recruiting, the same search as /find) and the published result of one trial (/api/results/<EU number>, the
same as its page). They give only what the public pages show, to anyone, signed in or not, and change nothing.
Links in the answers are paths on this site."""

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Response

from trialwatch import db
from trialwatch.checks import requirements as requirement_sets
from trialwatch.checks.views import FactView, ItemView, has_only, item_views, items_reported
from trialwatch.db import auth as auth_db
from trialwatch.db import core, overview
from trialwatch.db import items as items_db
from trialwatch.db import reference as reference_db
from trialwatch.db import search as search_db
from trialwatch.search import find as finding
from trialwatch.search import query as search_query
from trialwatch.search.constants import AGE_GROUP_WORDS, PHASE_WORDS
from trialwatch.search.routes import counted_find
from trialwatch.trials.routes import shown_judgement
from trialwatch.web.deps import Requires, country_names, default_settings

router = APIRouter()
# Sites placed by their address or postal code; any other distance is from the middle of their city
EXACT_PLACES = ("postcode", "source")
# Programs tell this answer from an address that isn't there by these words: don't change them
NO_RESULT = "TrialWatch has no published result for this EU trial number"


@router.get("/api/recruiting")
def recruiting(
    response: Response,
    q: str = "",
    what: str = "",
    where: str = "",
    km: str = "",
    age: str = "",
    sex: str = "",
    hv: str = "",
    phase: str = "",
    cat: str = "",
    page: int = 1,
    user: auth_db.User | None = Depends(Requires("view.recruiting")),
) -> dict:
    """The search of /find with the same parameters, 20 trials a page. As there, nothing about it is stored."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    params = finding.params_from(q, what, where, km, age, sex, hv, phase, cat, page)
    if not params.given():
        raise HTTPException(400, "say what to search for: q, what, where or cat")
    with db.connect_system() as conn:
        places_missing = reference_db.GEONAMES in reference_db.missing(conn)
        result = counted_find(conn, params)
    trials = []
    for hit in result.hits:
        trials.append(_recruiting_trial(hit, result.urls.get(hit.trial_id), result.why.get(hit.trial_id, [])))
    return {
        "read_as": search_query.describe(result.reading),
        "notes": result.reading.notes,
        "corrected": result.corrected,
        # nothing had every word: these trials have any of them
        "any_of_the_words": result.relaxed,
        # places can't be read now, so a place was looked for as a word
        "places_missing": places_missing,
        "total": result.total,
        "page": result.page,
        "pages": result.pages,
        "trials": trials,
    }


def _recruiting_trial(hit: search_db.SearchHit, register_url: str | None, why: list[str]) -> dict:
    nearest = None
    if hit.distance_km is not None:
        nearest = {
            "site": hit.site,
            "city": hit.site_city,
            "distance_km": round(hit.distance_km),
            "approximate": hit.precision not in EXACT_PLACES,
            "sites_within_distance": hit.sites_near,
        }
    return {
        "number": hit.source_key,
        "title": hit.title,
        "conditions": hit.conditions,
        "phase": PHASE_WORDS.get(hit.phase, hit.phase),
        "ages": [AGE_GROUP_WORDS[group] for group in hit.age_groups],
        "women": hit.female,
        "men": hit.male,
        "patients": hit.patients,
        "healthy_volunteers": hit.healthy_volunteers,
        "rare_disease": hit.rare,
        "recruiting_in": country_names(hit.recruiting_countries),
        "nearest_site": nearest,
        "updated": hit.source_updated_on,
        "found_because": why,
        "page": f"/trials/{hit.trial_id}",
        "register_url": register_url,
    }


@router.get("/api/results/{number}")
def result_of(
    number: str,
    response: Response,
    user: auth_db.User | None = Depends(Requires("view.published")),
) -> dict:
    """The published result of the trial with this EU number: each of the 24 items, with its questions and the
    quotes found. 404 without one, and for a pending trial (ADR-013), without saying which of these it is."""
    response.headers["X-Robots-Tag"] = "noindex"
    requirements = default_settings().requirements
    nothing = HTTPException(404, NO_RESULT)
    if "\x00" in number:
        # the database refuses it
        raise nothing
    with db.connect_system() as conn:
        found = core.trials_with_scheme(conn, "eu-ct", [number])
        if number not in found:
            raise nothing
        trial_id = found[number]
        row = overview.trial_row(conn, trial_id, requirements, published_only=True)
        # pending trials' judgements are left out here
        judgement = shown_judgement(overview.trial_judgements(conn, trial_id, published_only=True), None)
        if row is None or judgement is None:
            raise nothing
        asked = items_db.asked_questions(conn, judgement.run_id, trial_id)
        questions = overview.run_questions(conn, judgement.run_id, trial_id)
        steps = overview.run_steps(conn, judgement.run_id, trial_id)
    answer = {
        "number": row.name,
        "title": row.title,
        "sponsor": row.sponsor,
        "page": f"/trials/{trial_id}",
        "checked_on": judgement.started_at.date(),
        # the documents or the questions changed since
        "outdated": bool(row.label_outdated),
        "withdrawn": None,
        "nobody_took_part": judgement.label == overview.NOBODY,
        "unread": judgement.unread,
        # the trial has no results summary: all of this is what its study report has
        "only_study_report": has_only("study-report", steps),
        "share_reported": None,
        "items": [],
    }
    if judgement.withdrawn_at is not None:
        # a program would easily pass on what the check found without this, so it gets none of it
        answer["withdrawn"] = {"on": judgement.withdrawn_at.date(), "reason": judgement.withdrawn_note}
        answer["nobody_took_part"] = None
        answer["unread"] = None
        answer["only_study_report"] = None
        return answer
    if answer["nobody_took_part"]:
        return answer
    share = items_reported(judgement.parts).share
    if share is not None:
        answer["share_reported"] = round(share)
    for item in item_views(requirement_sets.load(requirements), judgement, asked, questions):
        answer["items"].append(_item(item))
    return answer


def _item(item: ItemView) -> dict:
    return {
        "code": item.code,
        "title": item.title,
        "answer": item.answer,
        "questions": [_question(fact) for fact in item.facts],
    }


def _question(fact: FactView) -> dict:
    """A question with its answer, and its quote only when the quote was found in the document."""
    question = {
        "text": fact.text,
        "answer": fact.answer,
        # the kind of document that alone has it ("study report"), when the results summary doesn't
        "only_in": fact.only_in,
        "read_from_picture": fact.from_picture,
        "quote": None,
        "page_no": None,
        "document": None,
    }
    evidence = fact.evidence
    if evidence is None or not evidence.found or not evidence.verified:
        return question
    question["quote"] = evidence.quote
    question["page_no"] = evidence.page_no
    if evidence.file_sha256 is not None:
        query = urlencode({"page": evidence.page_no})
        question["document"] = f"/files/{evidence.file_sha256.hex()}?{query}"
    return question

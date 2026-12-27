"""The gold pages, for staff: each dataset's items next to our judgements, one item with every judgement of its
trial, and the comparison (/comparison): every gold item's answer from the people who checked it by hand next to
TrialWatch's published result, and how often they agree. The comparison was public until 2026-12-27; it is hidden
for now, with no link to it (ADR-011)."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from trialwatch import db
from trialwatch.checks import requirements as requirement_sets
from trialwatch.db import overview
from trialwatch.gold import datasets as gold_datasets
from trialwatch.gold import readings
from trialwatch.gold.views import (
    GOLD_OURS_FILTERS,
    comparable,
    compared,
    gold_rows,
    gold_summary,
    keeps,
    set_aside,
    stored_identifiers,
)
from trialwatch.trials import readiness
from trialwatch.db import auth as auth_db
from trialwatch.web.deps import TEMPLATES, Requires, default_settings, running

router = APIRouter()


def _known_ref(refs: list[str], wanted: str) -> str:
    """The dataset a page shows: the one asked for when it exists, as the list of datasets names it (never the
    text a request sent), else the last in name order (the newest version of the last-named dataset)."""
    for ref in refs:
        if ref == wanted:
            return ref
    return refs[-1]


def _load_dataset(ref: str) -> gold_datasets.Dataset:
    try:
        return gold_datasets.load(ref)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc


# What the comparison's "TrialWatch" filter keeps (views.keeps)
PUBLIC_OURS_FILTERS = {
    "": "any TrialWatch result",
    "checked": "checked by TrialWatch",
    "agree": "TrialWatch agrees",
    "disagree": "TrialWatch disagrees",
    "false-accusation": "TrialWatch says not full, people said full",
    "not-synced": "not in TrialWatch",
}


@router.get("/comparison", response_class=HTMLResponse)
def comparison_page(
    request: Request,
    dataset: str = "",
    q: str = "",
    label: str = "",
    ours: str = "",
    user: auth_db.User = Depends(Requires("view.internal")),
) -> HTMLResponse:
    """Every hand-checked (gold) dataset, each with how often TrialWatch agrees with it, to choose one;
    and the chosen one's items, the people's answer next to TrialWatch's published result. Only published
    judgements are shown (checks.judgement_current: runs that ended), as on the public pages."""
    refs = gold_datasets.dataset_refs()
    context = {
        "refs": refs,
        "datasets": [],
        "dataset": None,
        "rows": [],
        "summary": None,
        "q": q,
        "label_filter": label,
        "ours": ours if ours in PUBLIC_OURS_FILTERS else "",
        "ours_filters": PUBLIC_OURS_FILTERS,
    }
    if not refs:
        return TEMPLATES.TemplateResponse(request, "comparison.html", context)
    chosen_ref = _known_ref(refs, dataset)
    with db.connect_system() as conn:
        state = overview.comparison_state(conn)
        for ref in refs:
            each = _load_dataset(ref)
            if ref == chosen_ref:
                rows = gold_rows(conn, each)
                summary = gold_summary(rows)
                shown = [row for row in rows if keeps(row, q.strip(), label, "", context["ours"])]
                context.update({"dataset": each, "rows": shown, "summary": summary})
            else:
                # the picker's other datasets: their summary as last worked out, while nothing it reads changed
                kept = _SUMMARIES.get(ref)
                summary = kept[1] if kept is not None and kept[0] == state else gold_summary(gold_rows(conn, each))
            _SUMMARIES[ref] = (state, summary)
            context["datasets"].append({"dataset": each, "summary": summary})
    return TEMPLATES.TemplateResponse(request, "comparison.html", context)


# Each gold dataset's comparison summary, with the state it was worked out from (overview.comparison_state):
# the public page shows every dataset's, and working one out reads all its items' trials and judgements
_SUMMARIES: dict[str, tuple[tuple, object]] = {}


@router.get("/gold", response_class=HTMLResponse)
def gold_page(
    request: Request,
    dataset: str = "",
    q: str = "",
    label: str = "",
    reviewers: str = "",
    ours: str = "",
    user: auth_db.User = Depends(Requires("view.internal")),
) -> HTMLResponse:
    refs = gold_datasets.dataset_refs()
    context = {
        "refs": refs,
        "dataset": None,
        "rows": [],
        "summary": None,
        "q": q,
        "label_filter": label,
        "reviewers": reviewers,
        "ours": ours,
        "ours_filters": GOLD_OURS_FILTERS,
        "lock_problems": gold_datasets.lock_problems(),
        "gold_dir": gold_datasets.gold_dir(),
    }
    if not refs:
        return TEMPLATES.TemplateResponse(request, "gold.html", context)
    chosen = _load_dataset(_known_ref(refs, dataset))
    with db.connect_system() as conn:
        rows = gold_rows(conn, chosen)
    shown = []
    for row in rows:
        if keeps(row, q.strip(), label, reviewers, ours):
            shown.append(row)
    context["dataset"] = chosen
    context["reading"] = readings.load(chosen.requirements)
    context["rows"] = shown
    context["summary"] = gold_summary(rows)
    return TEMPLATES.TemplateResponse(request, "gold.html", context)


@router.get("/gold/{name}/{version}/{key}", response_class=HTMLResponse)
def gold_item_page(
    request: Request,
    name: str,
    version: str,
    key: str,
    error: str | None = None,
    user: auth_db.User = Depends(Requires("view.internal")),
) -> HTMLResponse:
    dataset = _load_dataset(f"{name}/{version}")
    item = gold_datasets.find_item(dataset, key)
    if item is None:
        raise HTTPException(404, f"no item {key} in {dataset.ref}")
    with db.connect_system() as conn:
        found = overview.trials_for_identifiers(conn, stored_identifiers(item))
        trial_id = None
        for identifier in stored_identifiers(item):
            if identifier in found:
                trial_id = found[identifier]
                break
        judgements = []
        documents = []
        ready = False
        if trial_id is not None:
            judgements = overview.trial_judgements(conn, trial_id)
            documents = overview.trial_documents(conn, trial_id)
            reads = readings.load(dataset.requirements).requirements
            kinds = requirement_sets.load(reads).document_kinds
            ready = trial_id not in readiness.not_ready(conn, [trial_id], kinds)
    # (judgement, as the reviewers would have called it, compared with them)
    shown = []
    for judgement in judgements:
        if not comparable(judgement, dataset):
            continue
        ours = None
        comparison = None
        if not set_aside(dataset, judgement.latest_published_at):
            ours, comparison = compared(dataset, item, judgement)
        shown.append((judgement, ours, comparison))
    ct_numbers = []
    for identifier in item.identifiers:
        if identifier.scheme == "eu-ct":
            ct_numbers.append(identifier.value)
    context = {
        "dataset": dataset,
        "reading": readings.load(dataset.requirements),
        "item": item,
        "trial_id": trial_id,
        "compared": shown,
        "documents": documents,
        "ct_numbers": ct_numbers,
        "running": running(),
        "error": error,
        "ready": ready,
        "defaults": default_settings(),
        "reviewers_disagreed": gold_datasets.reviewers_disagreed(item),
    }
    return TEMPLATES.TemplateResponse(request, "gold_item.html", context)

"""The public report on the 24 items of Annex IV of the Clinical Trials Regulation: how many results summaries
have every item, which items are missing most often, and what each trial lacks, everywhere or in one country
(for its national regulator). Published results only, as on every public page (ADR-007)."""

from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from trialwatch import db
from trialwatch.checks import requirements as requirement_sets
from trialwatch.db import items as items_db
from trialwatch.geo import countries
from trialwatch.web.deps import TEMPLATES, items_requirements

router = APIRouter()
TRIALS_PER_PAGE = 100
# A page further than any list goes (an address someone typed): its offset must still fit the database
LAST_PAGE = 10_000
# The results the trials can be filtered by
LABELS = ("complete", "incomplete", "undecided", items_db.NOBODY)


@dataclass(frozen=True)
class TrialLine:
    """A trial of the report's list, with the items it lacks as a whole and in part."""

    trial: items_db.ItemTrial
    missing: list[str]
    partly: list[str]


def under_eu_law(rows: list[items_db.ItemTotals]) -> list[items_db.ItemTotals]:
    """The countries whose regulators apply Annex IV: those of the EU and the EEA. Trials have sites elsewhere too."""
    return [row for row in rows if countries.iso2_of(row.name) is not None]


def codes_with(parts: dict, answer: str) -> list[str]:
    """The items with this answer, in the items' order."""
    return sorted(code for code in parts if parts[code] == answer)


def lines_of(trials: list[items_db.ItemTrial]) -> list[TrialLine]:
    lines = []
    for trial in trials:
        if trial.label == items_db.NOBODY:
            # nothing is held against a trial that could report nothing
            lines.append(TrialLine(trial, [], []))
            continue
        missing = codes_with(trial.parts, requirement_sets.MISSING)
        partly = codes_with(trial.parts, requirement_sets.PARTLY_REPORTED)
        lines.append(TrialLine(trial, missing, partly))
    return lines


def most_lacking_first(counts: items_db.ItemCounts) -> float:
    """The order of the items' table: the largest share first, items with no decided answer last."""
    if counts.lacking is None:
        return 1
    return -counts.lacking


@router.get("/reports/items", response_class=HTMLResponse)
def items_report(request: Request, country: str = "", result: str = "", item: str = "", page: int = 1) -> HTMLResponse:
    requirements = items_requirements()
    titles = {}
    for code, part in requirement_sets.load(requirements).parts.items():
        titles[code] = part["title"]
    with db.connect_system() as conn:
        in_countries = under_eu_law(items_db.by_country(conn, requirements))
        # filters someone typed that name nothing here are not applied
        chosen_country = None
        for row in in_countries:
            if row.name.lower() == country.lower():
                chosen_country = row.name
        chosen_result = result if result in LABELS else None
        chosen_item = item if item in titles else None
        count = items_db.trial_count(conn, requirements, chosen_country, chosen_result, chosen_item)
        page = min(max(page, 1), LAST_PAGE)
        trials = items_db.trials(
            conn,
            requirements,
            chosen_country,
            chosen_result,
            chosen_item,
            offset=(page - 1) * TRIALS_PER_PAGE,
            limit=TRIALS_PER_PAGE,
        )
        total = items_db.totals(conn, requirements, chosen_country)
        counts = items_db.item_counts(conn, requirements, chosen_country)
    item_options = [(code, f"lacking {code}: {title}") for code, title in titles.items()]
    context = {
        "total": total,
        "counts": sorted(counts, key=most_lacking_first),
        "titles": titles,
        "countries": in_countries,
        "country_names": sorted(row.name for row in in_countries),
        "country": chosen_country,
        "result": chosen_result,
        "results": LABELS,
        "item": chosen_item,
        "item_options": item_options,
        "lines": lines_of(trials),
        "count": count,
        "page": page,
        "pages": max(1, -(-count // TRIALS_PER_PAGE)),
    }
    return TEMPLATES.TemplateResponse(request, "reports_items.html", context)

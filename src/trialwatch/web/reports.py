"""The public reports: checked trials by result per country (a world map, every country, and one country's
sponsors and trials) and per primary sponsor (every sponsor, and one sponsor's countries and trials, in one
country or all). Published results only, as on every public page (ADR-007)."""

from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from trialwatch import db
from trialwatch.db import overview
from trialwatch.db import reports as reports_db
from trialwatch.geo import countries
from trialwatch.web.deps import TEMPLATES, default_settings, see_other

router = APIRouter()
# The trials a report lists; the checked trials page has them all
TRIALS_SHOWN = 100


@router.get("/reports")
def reports() -> RedirectResponse:
    return see_other("/reports/countries")


@router.get("/reports/countries", response_class=HTMLResponse)
def countries_report(request: Request, country: str = "") -> HTMLResponse:
    requirements = default_settings().requirements
    with db.connect_system() as conn:
        rows = overview.reported_by_country(conn, requirements)
        total = reports_db.totals(conn, requirements)
    # the picker: a country chosen goes to its report
    for row in rows:
        if country and row.name.lower() == country.lower():
            return see_other(f"/reports/countries/{quote(row.name, safe='')}")
    # the map knows countries by code; one it can't place is still in the table
    values = {}
    unmapped = []
    for row in rows:
        if row.items_reported is None:
            # nothing to colour it by: nobody took part in its checked trials
            continue
        code = countries.map_code(row.name)
        if code is None:
            unmapped.append(row.name)
            continue
        if code in values:
            # two spellings of one country: the map shows the one with more trials (the table shows both)
            continue
        values[code] = {
            "share": round(row.items_reported),
            "total": row.total,
            "complete": row.complete,
            "incomplete": row.incomplete,
            "undecided": row.undecided,
            "link": f"/reports/countries/{quote(row.name, safe='')}",
        }
    context = {"rows": rows, "total": total, "values": values, "unmapped": unmapped}
    return TEMPLATES.TemplateResponse(request, "reports_countries.html", context)


@router.get("/reports/countries/{country}", response_class=HTMLResponse)
def country_report(request: Request, country: str) -> HTMLResponse:
    requirements = default_settings().requirements
    with db.connect_system() as conn:
        known = {row.name: row for row in overview.reported_by_country(conn, requirements)}
        if country not in known:
            # a country counts once whatever the case of its name: another spelling goes to the one shown
            for name in known:
                if name.lower() == country.lower():
                    return see_other(f"/reports/countries/{quote(name, safe='')}")
            raise HTTPException(404, f"No checked trial runs in {country}.")
        found = overview.PublicFilter(country=country)
        context = {
            "country": country,
            # where Annex IV applies: the EU and the EEA (web/items.py)
            "under_eu_law": countries.iso2_of(country) is not None,
            "total": known[country],
            "sponsors": reports_db.sponsors(conn, requirements, country=country),
            "trials": overview.published_trial_rows(conn, requirements, found, limit=TRIALS_SHOWN),
            "trial_count": overview.published_trial_count(conn, requirements, found),
            "countries": sorted(known),
        }
    return TEMPLATES.TemplateResponse(request, "reports_country.html", context)


@router.get("/reports/sponsors", response_class=HTMLResponse)
def sponsors_report(request: Request, q: str = "", page: int = 1) -> HTMLResponse:
    requirements = default_settings().requirements
    q = q.replace("\x00", "").strip()
    shown = reports_db.SPONSORS_SHOWN
    with db.connect_system() as conn:
        count = reports_db.sponsor_count(conn, requirements, search=q or None)
        pages = max(1, -(-count // shown))
        # an address someone typed (or kept from when there were more) may ask for any page: past the last,
        # it shows the last
        page = min(max(page, 1), pages)
        rows = reports_db.sponsors(conn, requirements, search=q or None, offset=(page - 1) * shown, limit=shown)
        total = reports_db.totals(conn, requirements)
    context = {"rows": rows, "q": q, "total": total, "count": count, "page": page, "pages": pages}
    return TEMPLATES.TemplateResponse(request, "reports_sponsors.html", context)


@router.get("/reports/sponsors/{organisation_id}", response_class=HTMLResponse)
def sponsor_report(request: Request, organisation_id: int, country: str = "") -> HTMLResponse:
    requirements = default_settings().requirements
    with db.connect_system() as conn:
        sponsor = reports_db.sponsor(conn, organisation_id)
        if sponsor is None:
            raise HTTPException(404, "No such sponsor.")
        if sponsor.id != organisation_id:
            return see_other(f"/reports/sponsors/{sponsor.id}")
        by_country = reports_db.sponsor_countries(conn, requirements, sponsor.id)
        if not by_country:
            raise HTTPException(404, f"{sponsor.name} has no checked trial.")
        chosen = country if country in {row.name for row in by_country} else None
        found = overview.PublicFilter(sponsor=sponsor.id, country=chosen)
        context = {
            "sponsor": sponsor,
            "chosen": chosen,
            "by_country": by_country,
            "total": reports_db.totals(conn, requirements, organisation_id=sponsor.id),
            "in_country": reports_db.totals(conn, requirements, country=chosen, organisation_id=sponsor.id)
            if chosen
            else None,
            "trials": overview.published_trial_rows(conn, requirements, found, limit=TRIALS_SHOWN),
            "trial_count": overview.published_trial_count(conn, requirements, found),
        }
    return TEMPLATES.TemplateResponse(request, "reports_sponsor.html", context)

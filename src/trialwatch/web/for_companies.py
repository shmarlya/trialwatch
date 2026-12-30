"""The pages for companies: what TrialWatch offers them, the review of returned results (a service) and the
connection for AI assistants (a product). Text only, with a few counts: a company asks for either by email, at the
address the privacy page names (config.privacy_contact); without one the pages ask for nothing.

They say only what is true today: whoever changes what TrialWatch offers changes these pages too."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from trialwatch import config, db
from trialwatch.db import reports as reports_db
from trialwatch.db import search as search_db
from trialwatch.web.deps import TEMPLATES, default_settings

router = APIRouter()


@router.get("/companies", response_class=HTMLResponse)
def overview_page(request: Request) -> HTMLResponse:
    with db.connect_system() as conn:
        total = reports_db.totals(conn, default_settings().requirements)
        recruiting = search_db.recruiting_count(conn)
    context = {"contact": config.privacy_contact(), "total": total, "recruiting": recruiting}
    return TEMPLATES.TemplateResponse(request, "companies.html", context)


@router.get("/companies/results-review", response_class=HTMLResponse)
def results_review(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request, "companies_review.html", {"contact": config.privacy_contact()})


@router.get("/companies/ai-assistant", response_class=HTMLResponse)
def ai_assistant(request: Request) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request, "companies_assistant.html", {"contact": config.privacy_contact()})

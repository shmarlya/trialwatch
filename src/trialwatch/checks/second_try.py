"""The second try (docs/checks.md): what the page text could not settle is asked once more with the PDF
pages themselves, so the model also sees tables whose text came out in pieces, charts and scans.

Only the pages that matter are sent, cut out of their files (cut_pages), at most the setup's
second_try_pages: about 30 fit under the length where Haiku's price goes up five times. The answers name a
page by its place in the file sent; page_as_registered gives the document's own page back.

A quote is still checked by code. When the page's text does not hold it, the page is read once more by OCR
(trials/ocr.py read_page), a reader that is not the model: words both of them read count, and the
judgement says they were read from the page's picture. This module picks and cuts the pages; evidence.py
asks and judges.
"""

import io
import logging
from dataclasses import dataclass, replace

import psycopg
import pypdf

from trialwatch import config
from trialwatch.checks.ask import MAX_FILES_BYTES
from trialwatch.checks.requirements import Question
from trialwatch.checks.retrieval import in_turns, search, search_query_for
from trialwatch.checks.settings import Settings
from trialwatch.db import core
from trialwatch.db.core import Page, TrialFile
from trialwatch.trials import ocr

log = logging.getLogger("trialwatch.checks")


@dataclass(frozen=True)
class PagesSent:
    """The pages of one document as a PDF of their own, in the order sent."""

    file: TrialFile
    pages: list[Page]


def pages_to_show(
    conn: psycopg.Connection,
    pages: list[Page],
    questions: list[Question],
    cited: dict[str, Page],
    settings: Settings,
) -> list[Page]:
    """The pages to show for these questions, at most settings.second_try_pages, in the documents' order:
    every page of a short trial; else, question by question, the page its first answer cited (`cited`, by
    question key) with its neighbours, then the best pages of the search."""
    if len(pages) <= settings.second_try_pages:
        return pages
    pages_by_question = []
    for question in questions:
        wanted = []
        if question.key in cited:
            wanted = _with_neighbours(cited[question.key], pages)
        found = search(conn, pages, search_query_for(question), settings.top_k, settings)
        pages_by_question.append(wanted + found.chosen)
    chosen = set()
    for page in in_turns(pages_by_question):
        if len(chosen) == settings.second_try_pages:
            break
        chosen.add((page.file, page.page_no))
    return [page for page in pages if (page.file, page.page_no) in chosen]


def _with_neighbours(cited: Page, pages: list[Page]) -> list[Page]:
    """The cited page first, then the page before and after it (a table's title or its last rows)."""
    neighbours = []
    for page in pages:
        if page.doc == cited.doc and abs(page.page_no - cited.page_no) == 1:
            neighbours.append(page)
    return [cited] + neighbours


def cut_pages(content: bytes, page_numbers: list[int]) -> bytes:
    """A PDF of these pages (1-based) of a PDF. The same pages always give the same bytes: a batch's answer
    is found again by its request (llm.request_key), and pypdfium2 writes a new file id every time."""
    reader = pypdf.PdfReader(io.BytesIO(content))
    writer = pypdf.PdfWriter()
    for page_no in page_numbers:
        writer.add_page(reader.pages[page_no - 1])
    cut = io.BytesIO()
    writer.write(cut)
    return cut.getvalue()


def pages_to_send(conn: psycopg.Connection, pages: list[Page]) -> list[PagesSent]:
    """These pages cut out of their documents' files, one PDF per document. A document that is no PDF, is
    too large or can't be cut is left out: its questions stay as the page text left them."""
    by_document: dict[int, list[Page]] = {}
    for page in pages:
        if page.doc not in by_document:
            by_document[page.doc] = []
        by_document[page.doc].append(page)
    sizes = core.file_sizes(conn, [document_pages[0].file for document_pages in by_document.values()])
    sent = []
    room = MAX_FILES_BYTES
    for document_pages in by_document.values():
        first = document_pages[0]
        if sizes[first.file] > MAX_FILES_BYTES:
            continue
        cut = _cut_or_none(conn, first.file, [page.page_no for page in document_pages])
        if cut is None or len(cut) > room:
            continue
        room -= len(cut)
        file = TrialFile(
            doc=first.doc,
            title=first.title,
            kind=first.kind,
            document_version_id=first.document_version_id,
            sha256=first.file,
            media_type="application/pdf",
            size_bytes=len(cut),
            content=cut,
        )
        sent.append(PagesSent(file, document_pages))
    return sent


def _cut_or_none(conn: psycopg.Connection, sha256: bytes, page_numbers: list[int]) -> bytes | None:
    content = core.file_content(conn, sha256)
    if not content.startswith(b"%PDF"):
        return None
    try:
        return cut_pages(content, page_numbers)
    except Exception as exc:  # whatever is wrong with a sponsor's PDF, the first answers stand
        log.warning("file %s: its pages can't be cut out: %s", sha256.hex()[:12], type(exc).__name__)
        return None


def answer_with_registered_page(answer: dict, sent: list[PagesSent]) -> dict:
    """The answer with the document's own page number in place of the page's place in the PDF sent (0, no
    page, when there is no such page)."""
    page_no = 0
    place = answer.get("page")
    for part in sent:
        if part.file.doc == answer.get("document") and isinstance(place, int) and 1 <= place <= len(part.pages):
            page_no = part.pages[place - 1].page_no
    changed = dict(answer)
    changed["page"] = page_no
    return changed


def page_read_by_ocr(conn: psycopg.Connection, page: Page) -> Page | None:
    """The page with the text OCR reads from its picture; None without OCR on this machine."""
    if not ocr.ocr_available():
        return None
    try:
        text = ocr.read_page(core.file_content(conn, page.file), page.page_no, config.ocr_languages())
    except Exception as exc:  # a page OCR can't read proves nothing: the question stays open
        log.warning("file %s page %s: not read by OCR: %s", page.file.hex()[:12], page.page_no, type(exc).__name__)
        return None
    return replace(page, text=text)

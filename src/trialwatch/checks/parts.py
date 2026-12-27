"""Reading documents too long for one request, such as a study report, part by part (docs/checks.md).

The next part to read is chosen for the questions still open: the best pages of the full-text search first,
then the rest, as long as the trial's pages in parts stay within the setup's pages_in_parts. What was found
so far goes along with each question (checks/ask.py), so nothing is lost between two parts, and a question is
asked until it is settled. This module picks the pages; evidence.py asks and judges.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field

import psycopg

from trialwatch.checks.requirements import Question
from trialwatch.checks.retrieval import file_weights, in_turns, search_query_for, search_terms
from trialwatch.checks.settings import Settings
from trialwatch.db import core
from trialwatch.db.core import Page

# A page by its file and number: a sponsor may have uploaded one file as two documents, and it is read once
Place = tuple[bytes, int]


@dataclass
class PartsRead:
    """What reading documents in parts came to."""

    # the best answer to each question, as the model gave it
    answers: dict[str, dict] = field(default_factory=dict)
    # the pages shown for each question, in the order read
    shown: dict[str, list[Page]] = field(default_factory=dict)
    # every page of the documents was read, so "not found" is the whole document
    whole: bool = False
    # why the reading stopped, when a call failed
    error: str | None = None


def place_of(page: Page) -> Place:
    return (page.file, page.page_no)


def places_of(pages: list[Page]) -> set[Place]:
    places = set()
    for page in pages:
        places.add(place_of(page))
    return places


def best_places(
    conn: psycopg.Connection, pages: list[Page], questions: list[Question], settings: Settings
) -> dict[str, list[Place]]:
    """Each question's best pages by the full-text search, best first, each with the pages after and before it
    (a table may run on), by question key. A place may come twice, or be no page of the documents."""
    weights = file_weights(pages, settings)
    files = sorted(weights)
    file_weight = [weights[file] for file in files]
    places = {}
    for question in questions:
        places[question.key] = []
        terms = search_terms(search_query_for(question))
        if not terms:
            continue
        # as many as may be read in all: enough of them are unread, however many were read
        for file, page_no, _rank in core.rank_pages(conn, files, terms, settings.pages_in_parts, file_weight):
            for near in (page_no, page_no + 1, page_no - 1):
                places[question.key].append((file, near))
    return places


def next_part(
    pages: list[Page], read: set[Place], best: dict[str, list[Place]], questions: list[Question], settings: Settings
) -> list[Page]:
    """The pages to read next for these questions, in the documents' order: at most settings.max_text_chars of
    text (a longer page is a part of its own), and with those in `read` at most settings.pages_in_parts.
    `best` has each question's best pages (best_places). Empty when nothing is left to read. The same answers
    so far always give the same part."""
    unread: dict[Place, Page] = {}
    for page in pages:
        if place_of(page) not in read and place_of(page) not in unread:
            unread[place_of(page)] = page
    room = settings.pages_in_parts - len(read)
    chosen: dict[Place, Page] = {}
    length = 0
    for page in _best_first(unread, best, questions):
        if len(chosen) >= room:
            break
        if place_of(page) in chosen:
            continue
        if chosen and length + len(page.text) > settings.max_text_chars:
            break
        chosen[place_of(page)] = page
        length += len(page.text)
    return sorted(chosen.values(), key=_position)


def _position(page: Page) -> tuple[int, int]:
    return (page.doc, page.page_no)


def _best_first(unread: dict[Place, Page], best: dict[str, list[Place]], questions: list[Question]) -> Iterator[Page]:
    """The unread pages: question by question, rank by rank, each question's best; then all of them in the
    documents' order. A page may come twice."""
    pages_by_question = []
    for question in questions:
        pages_by_question.append([unread[place] for place in best[question.key] if place in unread])
    yield from in_turns(pages_by_question)
    yield from unread.values()

"""Grounding for the evidence check (ADR-004): is a quote really on the page it cites, and could the
model have read a page at all.

Only verified quotes count for a judgement, and "not found" counts as "not reported" only when the
model read every page of the documents. Both tests lean towards "undecided" (a person decides):
- a quote must be at least MIN_QUOTE_CHARS long and occur on the cited page as whole words (ignoring
  case, spacing, dash and quote-mark variants, and hyphens that only break a word at a line end), so a
  token such as "NA" or "0" never verifies by turning up inside another word or number. Spacing may
  also differ inside words and numbers: a narrow table cell's text comes out of the PDF broken across
  lines ("469.\n49 (300\n.51"), and the model quotes it whole ("469.49 (300.51");
- a shorter quote counts only when it is numbers alone, the result cell of a table ("72.8 74.2"), and the
  page ties it to the registered item it answers (numbers_tied_to_item);
- a page counts as read only when its text holds at least MIN_LETTERS letters: a scanned page whose
  only text is a header or "Page 4 of 10" has a table the model never saw. Pages under that are looked
  at by OCR (trials/ocr.py): a picture's text is read from it, and a page that is no picture (a cover, a
  contents page) has no more text than its own, so it counts as read (was_read).
"""

import re
import unicodedata

from trialwatch.db.core import Page

# Shorter quotes ("NA", "0", "N/A") occur almost anywhere: they prove nothing
MIN_QUOTE_CHARS = 10
# A shorter quote of numbers alone needs this many digits: "0" or "12" is a page number or a group size
MIN_NUMBER_DIGITS = 3
# ... and at least this share of the item's words above it. Documents reword the registered endpoint
# ("subjects" for "participants"), so not every word can be asked for.
MIN_ITEM_WORDS_SHARE = 0.5
# Shorter words ("of", "the") say little about which endpoint a table is for
ITEM_WORD = re.compile(r"\w{4,}")
# Why a quote was not accepted, as the rules' trace shows it
NOT_ON_PAGE = "quote not on the cited page"
TOO_SHORT = "quote too short to prove anything"
NUMBERS_NOT_TIED = "numbers alone, not tied to this endpoint on the page"
# Fewer letters than this on a page (a header, a page number, a signature line): its content was an
# image the text layer does not have
MIN_LETTERS = 200


def replacement_table(characters: str, replacement: str) -> dict[int, str]:
    """A str.translate table that turns each of `characters` into `replacement`."""
    table = {}
    for character in characters:
        table[ord(character)] = replacement
    return table


def _quote_mark_table() -> dict[int, str]:
    """Curly and low single quotes become ', double ones become "."""
    table = replacement_table("‘’‚‛", "'")
    double_quotes = replacement_table("“”„‟", '"')
    for code, replacement in double_quotes.items():
        table[code] = replacement
    return table


# PDF text extraction and the model write dashes and quote marks in different Unicode forms
_DASHES = replacement_table("‐‑‒–—−", "-")
_QUOTES = _quote_mark_table()


def normalise(text: str) -> str:
    # NFKC folds compatibility forms such as ligatures and non-breaking spaces into plain letters and spaces
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_DASHES)
    text = text.translate(_QUOTES)
    text = text.lower()
    words = text.split()
    return " ".join(words)


# A hyphen at the end of a line, between two word characters: "cross-\nover", "partici-\npants". The
# spaces around the line break are spaces and tabs only, so a long run of blank lines can't make the
# search slow.
LINE_BREAK_HYPHEN = re.compile(r"(?<=\w)[-‐‑‒–—−][ \t\r]*\n[ \t\r]*(?=\w)")


def page_text_variants(text: str) -> list[str]:
    """The page text as extracted, plus two readings of hyphens at line breaks: a compound word
    kept whole ("cross-over") and a word split only by the layout ("participants")."""
    variants = [text]
    if LINE_BREAK_HYPHEN.search(text):
        variants.append(LINE_BREAK_HYPHEN.sub("-", text))
        variants.append(LINE_BREAK_HYPHEN.sub("", text))
    return variants


def _edge_is_open(quote_character: str, text_character: str) -> bool:
    """A quote that starts or ends with a letter or digit may not continue a word of the page."""
    if not quote_character.isalnum():
        return True
    return not text_character.isalnum()


def occurs_as_words(quote: str, text: str) -> bool:
    """`quote` occurs in `text` without starting or ending inside a word or number of it."""
    start = text.find(quote)
    while start >= 0:
        end = start + len(quote)
        open_before = start == 0 or _edge_is_open(quote[0], text[start - 1])
        open_after = end == len(text) or _edge_is_open(quote[-1], text[end])
        if open_before and open_after:
            return True
        start = text.find(quote, start + 1)
    return False


def occurs_as_words_ignoring_spaces(quote: str, text: str) -> bool:
    """`quote` occurs in `text` when spaces are left out of both, without starting or ending inside a
    word or number of `text` as it is spaced: "469.49 (300.51" in "469. 49 (300 .51", not "12 participants"
    in "112 participants". Both are normalised (single spaces)."""
    compact_quote = quote.replace(" ", "")
    if not compact_quote:
        return False
    compact = []
    positions = []
    for position, character in enumerate(text):
        if character != " ":
            compact.append(character)
            positions.append(position)
    compact_text = "".join(compact)
    start = compact_text.find(compact_quote)
    while start >= 0:
        first = positions[start]
        last = positions[start + len(compact_quote) - 1]
        open_before = first == 0 or _edge_is_open(compact_quote[0], text[first - 1])
        open_after = last + 1 == len(text) or _edge_is_open(compact_quote[-1], text[last + 1])
        if open_before and open_after:
            return True
        start = compact_text.find(compact_quote, start + 1)
    return False


def verify(quote: str, page: Page | None) -> bool:
    """The quote is long enough to prove something and occurs on the page (see the module's docstring)."""
    if page is None:
        return False
    quote = normalise(quote)
    if len(quote) < MIN_QUOTE_CHARS:
        return False
    variants = []
    for variant in page_text_variants(page.text):
        variants.append(normalise(variant))
    for text in variants:
        if occurs_as_words(quote, text):
            return True
    # without its spaces, a quote must still be long enough to prove something ("1 2 3 4 5 6" is not)
    if len(quote.replace(" ", "")) < MIN_QUOTE_CHARS:
        return False
    for text in variants:
        if occurs_as_words_ignoring_spaces(quote, text):
            return True
    return False


def _continues_number(text: str, start: int, end: int) -> bool:
    """The number at the edge of text[start:end] goes on outside it: "72" or "8" of "72.8", "3.6" of "-3.6"."""
    before = text[max(start - 2, 0) : start]
    after = text[end : end + 2]
    if before.endswith("-") or re.fullmatch(r"\d[.,]", before):
        return True
    return re.fullmatch(r"[.,]\d", after) is not None


def number_positions(quote: str, text: str) -> list[int]:
    """Where a quote of numbers alone occurs in `text` as whole numbers. Both are normalised."""
    positions = []
    start = text.find(quote)
    while start >= 0:
        end = start + len(quote)
        open_before = start == 0 or _edge_is_open(quote[0], text[start - 1])
        open_after = end == len(text) or _edge_is_open(quote[-1], text[end])
        if open_before and open_after and not _continues_number(text, start, end):
            positions.append(start)
        start = text.find(quote, start + 1)
    return positions


def is_numbers_alone(quote: str) -> bool:
    """No letters, and enough digits to be a result rather than a page number or a group size."""
    digits = [character for character in quote if character.isdigit()]
    return letters(quote) == 0 and len(digits) >= MIN_NUMBER_DIGITS


def share_of_words(item_text: str, text: str) -> float:
    """The share of an item's words that occur in `text` (normalised); 0 for an item without any."""
    item_words = set(ITEM_WORD.findall(normalise(item_text)))
    if not item_words:
        return 0.0
    found = item_words & set(ITEM_WORD.findall(text))
    return len(found) / len(item_words)


def numbers_tied_to_item(
    quote: str, page: Page | None, page_before: Page | None, item_text: str | None, other_items: list[str]
) -> bool:
    """A quote of numbers alone, too short for verify(), is the registered item's result:
    - the numbers occur exactly once on the page;
    - at least MIN_ITEM_WORDS_SHARE of the item's words stand above them, on that page or the one before
      (a table's title is often there); text below the numbers is the next endpoint's;
    - none of the trial's other items fits the text above better: the table may be that one's."""
    if page is None or not item_text:
        return False
    quote = normalise(quote)
    if not is_numbers_alone(quote):
        return False
    text = normalise(page.text)
    positions = number_positions(quote, text)
    if len(positions) != 1:
        return False
    above = text[: positions[0]]
    if page_before is not None:
        above = f"{normalise(page_before.text)} {above}"
    share = share_of_words(item_text, above)
    if share < MIN_ITEM_WORDS_SHARE:
        return False
    for other in other_items:
        if share_of_words(other, above) > share:
            return False
    return True


def why_not_verified(quote: str, page: Page | None) -> str:
    """Why neither verify() nor numbers_tied_to_item() accepted this quote."""
    quote = normalise(quote)
    if len(quote) >= MIN_QUOTE_CHARS:
        return NOT_ON_PAGE
    if not is_numbers_alone(quote):
        return TOO_SHORT
    if page is None or not number_positions(quote, normalise(page.text)):
        return NOT_ON_PAGE
    return NUMBERS_NOT_TIED


def verify_in_text(quote: str, text: str) -> bool:
    """The quote occurs in a short text (a registry field, not a page) as whole words: at least
    MIN_QUOTE_CHARS long, or the whole field (a condition can be one short word, "Asthma")."""
    quote = normalise(quote)
    if not quote:
        return False
    whole = normalise(text)
    if quote == whole:
        return True
    if len(quote) < MIN_QUOTE_CHARS:
        return False
    return occurs_as_words(quote, whole)


def letters(text: str) -> int:
    count = 0
    for character in text:
        if character.isalpha():
            count += 1
    return count


def has_readable_text(page: Page) -> bool:
    """The page's text holds enough letters for the model to have read its content."""
    return letters(page.text) >= MIN_LETTERS


def was_read(page: Page) -> bool:
    """The model read all the page has: its text has enough letters, or OCR found the page is no picture
    (is_picture False: a cover, contents or signature page whose few words are all there is). A page under
    the letters that is a picture, or that OCR has not looked at, may hold what its text lacks."""
    return has_readable_text(page) or page.is_picture is False


def every_page_readable(pages: list[Page]) -> bool:
    for page in pages:
        if not was_read(page):
            return False
    return True


def read_enough(pages: list[Page], unreadable_allowed: int) -> bool:
    """Answers from these pages count as reading the whole document: some page has readable text, and
    at most `unreadable_allowed` may not have been read (was_read: a page OCR has not looked at with too
    few letters, often a cover or signature page, though nothing on it can hold a result)."""
    unreadable = 0
    for page in pages:
        if not was_read(page):
            unreadable += 1
    return unreadable <= unreadable_allowed and some_page_readable(pages)


def some_page_readable(pages: list[Page]) -> bool:
    for page in pages:
        if has_readable_text(page):
            return True
    return False

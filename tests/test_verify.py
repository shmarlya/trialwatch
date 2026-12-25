"""Grounding for the evidence check (checks/verify.py): a quote counts only when it is on the page it
cites, as whole words and long enough to prove something; a page counts as read only when its text
layer holds enough letters."""

from dataclasses import replace

from trialwatch.checks import verify
from trialwatch.db.core import Page


def a_page(text):
    return Page(b"x", 1, "", 1, text, 1, "results-summary")


def test_verify_ignores_case_spacing_and_dashes():
    page = a_page("Mean change –3.5\n(SD 1.2) in the  ACTIVE arm")
    assert verify.verify("mean change -3.5 (SD 1.2) in the active arm", page)
    assert not verify.verify("mean change -3.6", page)
    assert not verify.verify("", page)
    assert not verify.verify("mean change -3.5", None)


def test_verify_accepts_a_hyphen_at_a_line_break():
    page = a_page("a placebo-controlled, cross-\nover study in 20 partici-\npants")
    assert verify.verify("cross-over study in 20", page)
    assert verify.verify("in 20 participants", page)
    assert verify.verify("cross- over study", page)


def test_a_quote_too_short_to_prove_anything_never_verifies():
    page = a_page("Outcome: NA. Deaths: 0. Withdrawn: N/A. Serious adverse events: none.")
    for quote in ("NA", "0", "N/A", "none.", "Deaths: 0"):
        assert not verify.verify(quote, page), quote
    # MIN_QUOTE_CHARS characters, as they are compared (normalised)
    assert len("Deaths: 0.") == verify.MIN_QUOTE_CHARS
    assert verify.verify("Deaths: 0.", page)


def test_a_quote_must_not_start_or_end_inside_a_word_or_number_of_the_page():
    page = a_page("In total 112 participants were randomised; 4 participants withdrew.")
    assert not verify.verify("12 participants", page)
    assert verify.verify("112 participants", page)
    assert not verify.verify("112 participant", page)
    assert not verify.verify("otal 112 participants", page)
    assert verify.verify("4 participants withdrew", page)
    # punctuation at the quote's edge may stand next to anything
    assert verify.verify("; 4 participants", page)
    assert verify.occurs_as_words("12 participants", "112 participants and 12 participants")
    assert not verify.occurs_as_words("na", "not analysed: n/a, nan")


def test_a_page_counts_as_read_only_with_enough_letters():
    assert not verify.has_readable_text(a_page("Page 4 of 10"))
    assert not verify.has_readable_text(a_page("Confidential - Example Pharma - Page 4 of 10\n12.3 45.6 78.9 101.2"))
    letters = "word " * 50
    assert verify.letters(letters) == verify.MIN_LETTERS
    assert verify.has_readable_text(a_page(letters))
    # one letter short: digits and punctuation are not letters
    almost = "word " * 49 + "wor 1234567890 ... ;;;"
    assert verify.letters(almost) == verify.MIN_LETTERS - 1
    assert not verify.has_readable_text(a_page(almost))
    pages = [a_page(letters), a_page("Page 4 of 10")]
    assert verify.some_page_readable(pages) and not verify.every_page_readable(pages)
    assert verify.every_page_readable([a_page(letters)])
    assert not verify.some_page_readable([])


def test_a_short_note_is_text_to_ask_about_unless_a_page_may_be_a_picture():
    note = "No patients were included, therefore there are no results."
    read = replace(a_page(note), is_picture=False)
    assert verify.some_page_readable([read])
    # OCR has not looked at it, or it is a picture with a header: its content may be missing
    assert not verify.some_page_readable([a_page(note)])
    assert not verify.some_page_readable([replace(a_page(note), is_picture=True)])
    assert not verify.some_page_readable([read, a_page("")])
    assert not verify.some_page_readable([replace(a_page("Page 1"), is_picture=False)])


def test_text_is_compared_in_one_normal_form():
    # a ligature and a no-break space from a PDF, typographic quotes and dashes from the model
    assert verify.normalise("Efﬁcacy “primary” end–point ‘a’") == "efficacy \"primary\" end-point 'a'"
    assert verify.page_text_variants("no hyphen at a line end") == ["no hyphen at a line end"]
    assert verify.page_text_variants("cross-\nover") == ["cross-\nover", "cross-over", "crossover"]


def test_a_quote_of_a_table_cell_broken_across_lines_verifies():
    """A narrow table cell comes out of the PDF in pieces; the model quotes the number whole."""
    page = a_page("Flu A1 Assay 1\n469.\n49 \n(300\n.51 \nto \n733.\n47) \n335.")
    assert verify.verify("469.49 (300.51 to 733.47)", page)
    # still whole words and numbers of the page as it is spaced
    page = a_page("In total 112 participants were randomised")
    assert not verify.verify("12 participants were", page)
    assert verify.find_ignoring_spaces("112participants", "in total 112 participants") == (9, 25)
    assert verify.find_ignoring_spaces("12participants", "in total 112 participants") is None
    # without its spaces, a quote must still be long enough to prove something
    assert not verify.verify("1 2 3 4 5 6", a_page("123456 and more"))


ITEM = "Percentage of participants with ≥1 nonserious AE"
TABLE = "Percentage of Participants with ≥1 Nonserious AE\nNumber analysed\n2409\n1202\n(Not Applicable)\n72.8\n74.2\n"


def test_numbers_alone_count_when_the_page_ties_them_to_the_item():
    """Trial 82: the result cell of a table is 9 characters, too short for verify()."""
    page = a_page(TABLE)
    assert not verify.verify("72.8\n74.2", page)
    assert verify.numbers_tied_to_item("72.8\n74.2", page, None, ITEM, [])
    # the table's title may be on the page before
    assert verify.numbers_tied_to_item("91.8", a_page("Number 91.8"), a_page(ITEM), ITEM, [])
    # a question about no registered item (the participant count) has nothing to tie numbers to
    assert not verify.numbers_tied_to_item("72.8\n74.2", page, None, None, [])
    assert not verify.numbers_tied_to_item("72.8\n74.2", None, page, ITEM, [])


def test_numbers_alone_must_occur_once_and_below_the_items_words():
    assert not verify.numbers_tied_to_item("72.8", a_page(TABLE + "72.8"), None, ITEM, [])
    # below the numbers is the next endpoint's title
    assert not verify.numbers_tied_to_item("91.8", a_page(f"Number 91.8 {ITEM}"), None, ITEM, [])
    assert not verify.numbers_tied_to_item("72.8 74.2", a_page(TABLE), None, "Overall survival at month twelve", [])


def test_numbers_alone_are_not_counted_for_an_item_when_another_fits_the_table_better():
    page = a_page("Total gastrointestinal transit time 72.8")
    assert not verify.numbers_tied_to_item(
        "72.8", page, None, "Colorectal transit time", ["Total gastrointestinal transit time"]
    )
    assert verify.numbers_tied_to_item(
        "72.8", page, None, "Total gastrointestinal transit time", ["Colorectal transit time"]
    )


def test_a_short_result_cell_with_its_label_counts_when_tied_to_the_item():
    """Trial 7231: "DCR 80.0%" is 9 characters."""
    item = "Disease control rate (DCR) after 6 months from study entry"
    page = a_page("End Point #1 - Disease Control Rate, 6 months\nPatients with DC 36/45\nDCR     80.0%\nExact 95% CI")
    assert not verify.verify("DCR 80.0%", page)
    assert verify.numbers_tied_to_item("DCR 80.0%", page, None, item, [])
    assert not verify.numbers_tied_to_item("DCR 80.0%", page, None, "Change in haemoglobin", [])
    assert not verify.numbers_tied_to_item("DCR 90.0%", page, None, item, [])


def test_a_result_with_a_few_words_changed_counts_by_its_numbers():
    """Trial 690: the model shortened "confidence interval" and "hazard ratio" to "CI" and "HR"."""
    page = a_page(
        "A hazard ratio (HR) [95% confidence interval (CI)] of 0.65 [0.45, 0.94] and a p-value of 0.021 were "
        "reported from the stratified model. Later 0.70 [0.50, 0.98]."
    )
    quote = "A HR [95% CI] of 0.65 [0.45, 0.94] and a p-value of 0.021 were reported from the stratified model."
    assert not verify.verify(quote, page)
    assert verify.numbers_in_order(quote, page)
    # another number, another order, a number left out, a lost minus sign
    assert not verify.numbers_in_order(quote.replace("0.021", "0.012"), page)
    assert not verify.numbers_in_order(quote.replace("0.45, 0.94", "0.94, 0.45"), page)
    assert not verify.numbers_in_order(quote.replace("0.45, ", ""), page)
    assert not verify.numbers_in_order("fell by 1.5 (2.5 to 3.5)", a_page("fell by -1.5 (2.5 to 3.5)"))
    # other words, or too few numbers
    assert not verify.numbers_in_order("The median age in the placebo arm was 95 0.65 0.45 0.94 0.021", page)
    assert not verify.numbers_in_order("The hazard ratio was 0.70, model stratified", page)
    assert not verify.numbers_in_order(quote, None)


def test_the_numbers_of_a_changed_result_must_stand_together():
    page = a_page("mean 1.5 " + "and more words of the page " * 20 + "2.5 change 3.5")
    assert not verify.numbers_in_order("mean change 1.5 2.5 3.5", page)


def test_the_text_around_a_quote_is_what_stands_next_to_it():
    page = a_page("x" * 500 + " Number of subjects enrolled\nBelgium:\n36 Part 1 " + "y" * 500)
    around = verify.text_around("Belgium: 36", page)
    assert "number of subjects enrolled belgium: 36 part 1" in around
    assert len(around) == verify.CHARS_BEFORE + len("belgium: 36") + verify.CHARS_AFTER
    assert verify.text_around("France: 36", page) == ""


def test_numbers_alone_must_be_whole_numbers_with_enough_digits():
    for quote in ("0", "12", "NA 12"):
        assert not verify.numbers_tied_to_item(quote, a_page(f"{ITEM} {quote}"), None, ITEM, []), quote
    for quote, on_page in (("728", "728.5"), ("728", "1.728"), ("3.65", "-3.65"), ("728", "1728")):
        assert not verify.numbers_tied_to_item(quote, a_page(f"{ITEM} {on_page}"), None, ITEM, []), on_page


def test_a_rejected_quote_says_why():
    page = a_page(TABLE)
    assert verify.why_not_verified("mean change 3.6", page) == verify.NOT_ON_PAGE
    assert verify.why_not_verified("99.9", page) == verify.NOT_ON_PAGE
    assert verify.why_not_verified("NA", page) == verify.TOO_SHORT
    assert verify.why_not_verified("72.8 74.2", page) == verify.NOT_TIED

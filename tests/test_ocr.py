"""OCR for pages that are pictures (trials/ocr.py): which pages are looked at, which are pictures, and
what is stored of them (trials/pages.py, db/core.py)."""

import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from trialwatch.db import core
from trialwatch.trials import ocr, pages


def pdf_cover_then_picture() -> bytes:
    """Two pages: a cover with a few words, and a page that is one picture (a scanned table)."""
    writer = PdfWriter()
    cover = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    cover[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    words = DecodedStreamObject()
    words.set_data(b"BT /F1 12 Tf 20 100 Td (Clinical study report) Tj ET")
    cover[NameObject("/Contents")] = writer._add_object(words)
    scan = writer.add_blank_page(width=200, height=200)
    image = DecodedStreamObject()
    image.set_data(bytes([128]) * 64)
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(8),
            NameObject("/Height"): NumberObject(8),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    scan[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): writer._add_object(image)})}
    )
    draw = DecodedStreamObject()
    draw.set_data(b"q 200 0 0 200 0 0 cm /Im1 Do Q")
    scan[NameObject("/Contents")] = writer._add_object(draw)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def pdf_with_image(width: int, height: int) -> bytes:
    """One 200 x 200 page with an image drawn at the bottom left, this many points wide and high."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    image = DecodedStreamObject()
    image.set_data(bytes([128]) * 64)
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(8),
            NameObject("/Height"): NumberObject(8),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): writer._add_object(image)})}
    )
    draw = DecodedStreamObject()
    draw.set_data(f"q {width} 0 0 {height} 0 0 cm /Im1 Do Q".encode())
    page[NameObject("/Contents")] = writer._add_object(draw)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


TABLE = "Primary endpoint: change from baseline, treatment group versus placebo, mean difference. " * 4


def reads_a_table(picture: bytes, languages: str) -> str:
    assert picture.startswith(b"P5\n") and languages == "eng"
    return TABLE


def test_only_pages_under_the_letters_are_looked_at():
    assert ocr.pages_to_look_at(["Page 1 of 3", "word " * 50, ""]) == [1, 3]


def test_a_picture_is_read_and_a_page_of_few_words_is_marked_as_no_picture():
    looks = ocr.look_at_pages(
        pdf_cover_then_picture(), {1: "Clinical study report", 2: ""}, "eng", read_picture=reads_a_table
    )
    assert looks == {1: ocr.Look(is_picture=False), 2: ocr.Look(is_picture=True, text=TABLE)}


def pdf_of_drawings(shapes: int) -> bytes:
    """One page without text or images, drawn with this many line shapes (a chart, or text as outlines)."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    lines = DecodedStreamObject()
    lines.set_data(b"".join(f"{10 + i} 10 m {10 + i} 190 l S\n".encode() for i in range(shapes)))
    page[NameObject("/Contents")] = writer._add_object(lines)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_a_page_drawn_with_many_shapes_is_a_picture_and_a_few_rules_are_not():
    drawn = ocr.look_at_pages(pdf_of_drawings(ocr.DRAWN_SHAPES), {1: ""}, "eng", read_picture=reads_a_table)
    assert drawn == {1: ocr.Look(is_picture=True, text=TABLE)}
    ruled = ocr.look_at_pages(pdf_of_drawings(3), {1: ""}, "eng", read_picture=reads_a_table)
    assert ruled == {1: ocr.Look(is_picture=False)}


def test_past_the_most_image_pages_ocr_stops_and_the_file_is_left_for_the_next_pass(monkeypatch):
    monkeypatch.setattr(ocr, "MAX_IMAGE_PAGES", 1)
    looks = ocr.look_at_pages(pdf_cover_then_picture(), {1: "", 2: ""}, "eng", read_picture=reads_a_table)
    # the cover is no picture and costs nothing; the picture is read; nothing after it would be
    assert looks == {1: ocr.Look(is_picture=False), 2: ocr.Look(is_picture=True, text=TABLE)} and looks.complete
    monkeypatch.setattr(ocr, "MAX_IMAGE_PAGES", 0)
    cut = ocr.look_at_pages(pdf_cover_then_picture(), {2: ""}, "eng", read_picture=reads_a_table)
    assert cut == {} and not cut.complete
    # not marked as looked at for everything: the next pass takes the file again, for the pages not stored
    assert pages.looked_for(pages.page_looks({2: ""}, cut, "tesseract 5")) is None
    assert pages.looked_for(pages.page_looks({1: "", 2: ""}, looks, "tesseract 5")) == ocr.LOOKS_FOR


def test_ocr_text_replaces_the_text_layer_only_when_it_has_more_letters():
    looks = {
        1: ocr.Look(is_picture=False),
        2: ocr.Look(is_picture=True, text=TABLE),
        3: ocr.Look(is_picture=True, text="x"),
    }
    stored = pages.page_looks(["Cover", "", "Figure 2: hazard ratio by subgroup"], looks, "tesseract 5")
    assert stored == {
        1: core.PageLook(False, None, "tesseract 5"),
        2: core.PageLook(True, TABLE, "tesseract 5"),
        3: core.PageLook(True, None, "tesseract 5"),
    }
    assert pages.page_looks(["Cover"], None, None) is None


def test_ocr_that_fails_leaves_the_text_layer(monkeypatch):
    monkeypatch.setattr(ocr, "ocr_available", lambda: True)

    def broken(*args, **kwargs):
        raise RuntimeError("tesseract failed: no eng.traineddata")

    monkeypatch.setattr(ocr, "look_at_pages", broken)
    read = pages.read_pictures(b"%PDF", ["Cover", ""])
    assert read == pages.FileText(["Cover", ""])


@pytest.mark.skipif(not ocr.ocr_available(), reason="tesseract is not installed here")
def test_tesseract_reads_a_drawn_page():
    looks = ocr.look_at_pages(pdf_cover_then_picture(), {2: ""}, "eng")
    assert looks[2].is_picture and looks[2].text is not None


# --- garbled text layers and images on text pages --------------------------------------------------

WORDS = "The patients in the treatment group were followed for safety and efficacy outcomes. " * 4


def shifted(text: str) -> str:
    """Text as a font without a usable Unicode map gives it: every character 29 lower ("The" -> "7KH")."""
    return "".join(chr(ord(c) - ocr.CIPHER_SHIFT) if 33 + ocr.CIPHER_SHIFT <= ord(c) <= 126 else c for c in text)


def test_a_shifted_or_control_character_text_layer_is_garbled_and_words_are_not():
    assert ocr.is_garbled(shifted(WORDS))
    assert ocr.is_garbled("\x03\x10\x14\x15 " * 30 + "ok")
    assert not ocr.is_garbled(WORDS)
    # a table of capitals that shifting happens to turn into words is not garbled: it has lower case
    assert not ocr.is_garbled(
        "PEMBROLIZUMAB (MK-3475) PAGE 41 CLINICAL STUDY REPORT Participants With Adverse "
        "Events by Maximum Toxicity Grade " * 3
    )
    # one private-use character for a symbol (a "\u2265" drawn from a symbol font) is not
    assert not ocr.is_garbled(WORDS + "Grade \uf0b32 events")


def test_a_garbled_page_is_read_whole_and_its_text_replaces_the_layer():
    garbled = shifted(WORDS)
    looks = ocr.look_at_pages(pdf_cover_then_picture(), {1: garbled}, "eng", read_picture=reads_a_table)
    assert looks == {1: ocr.Look(is_picture=False, text=TABLE)}
    stored = pages.page_looks({1: garbled}, looks, "tesseract 5")
    assert stored == {1: core.PageLook(False, TABLE, "tesseract 5", "page")}


def test_a_table_image_on_a_page_with_text_is_read_and_added_to_it():
    # a wide, low image (a results table: 90% of the width, 12% of the height) on a page whose text is right
    table = pdf_with_image(180, 24)
    looks = ocr.look_at_pages(table, {1: WORDS}, "eng", read_picture=reads_a_table)
    assert looks == {1: ocr.Look(is_picture=False, text=TABLE.strip(), read_as=ocr.ADDS)}
    stored = pages.page_looks({1: WORDS}, looks, "tesseract 5")
    assert stored == {1: core.PageLook(False, TABLE.strip(), "tesseract 5", "images")}
    # a logo (narrow), a rule (low) or the whole page's image under its text (a scan with its text): not read
    for width, height in ((40, 40), (180, 4), (200, 200)):
        assert ocr.look_at_pages(pdf_with_image(width, height), {1: WORDS}, "eng", read_picture=reads_a_table) == {}
    # nothing OCR can read in it: the layer stays, and the page is stored as looked at, not to be read again
    empty = ocr.look_at_pages(table, {1: WORDS}, "eng", read_picture=lambda p, lang: " - ")
    assert empty == {1: ocr.Look(is_picture=False)}
    assert pages.page_looks({1: WORDS}, empty, "tesseract 5") == {1: core.PageLook(False, None, "tesseract 5", "page")}


def test_a_file_the_page_cap_cut_short_goes_on_past_pages_that_gave_nothing(monkeypatch):
    """Each pass skips the pages stored before, those OCR kept nothing of too: a file cut short gets further."""
    monkeypatch.setattr(ocr, "MAX_IMAGE_PAGES", 1)
    garbled = shifted(WORDS)
    first = ocr.look_at_pages(pdf_cover_then_picture(), {1: garbled, 2: ""}, "eng", read_picture=lambda p, lang: "")
    stored = pages.page_looks({1: garbled, 2: ""}, first, "tesseract 5")
    assert list(stored) == [1] and not stored.complete
    second = ocr.look_at_pages(
        pdf_cover_then_picture(), {1: garbled, 2: ""}, "eng", read_picture=reads_a_table, skip=set(stored)
    )
    assert second == {2: ocr.Look(is_picture=True, text=TABLE)} and second.complete


def test_pages_looked_at_before_are_not_looked_at_again():
    looks = ocr.look_at_pages(
        pdf_cover_then_picture(), {1: "Clinical study report", 2: ""}, "eng", read_picture=reads_a_table, skip={2}
    )
    assert looks == {1: ocr.Look(is_picture=False)}


def test_a_page_reads_the_text_its_images_add_after_its_layer(conn):
    from test_evidence import PAGES, pages_with, seed, trial_file

    trial = seed(conn, pages_with([WORDS]))
    sha = trial_file(conn, trial)
    page = len(PAGES) + 1
    assert core.save_page_looks(
        conn, sha, {page: core.PageLook(False, TABLE, "tesseract 5", "images")}, ocr.LOOKS_FOR
    ) == [trial]
    text, letters = conn.execute(
        "SELECT text, letters FROM core.page_text WHERE file_sha256 = %s AND page_no = %s", (sha, page)
    ).fetchone()
    assert text == WORDS + "\n" + TABLE and letters == ocr.letters(WORDS) + ocr.letters(TABLE)
    # both are searched
    assert core.rank_pages(conn, [sha], ["baseline"], 10)[0][1] == page
    assert core.rank_pages(conn, [sha], ["efficacy"], 10)[0][1] == page
    # the file is looked at for everything OCR looks for now: no pass takes it again
    assert core.files_for_ocr(conn, [trial], None, 1000, ocr.LOOKS_FOR) == []
    assert core.files_for_ocr(conn, [trial], None, 1000, "something more") == [sha]

"""Text a page's text layer lacks, read by OCR (pypdfium2 draws the page, tesseract reads it). Three cases,
each page of a file looked at once (LOOKS_FOR names them; a file looked at for less is looked at again):

1. **A picture**: a page under MIN_LETTERS letters that an image covers (a scanned page, a results table
   saved as an image) or that is drawn with many shapes (a chart, text drawn as outlines). Its whole text
   is read, and **replaces** its text layer. A page under MIN_LETTERS that is no picture (a blank, cover,
   contents or signature page) has no other text than its own, and a check may count it as read.
2. **A garbled text layer**: text a font without a usable Unicode map turns into nonsense ("7KH" for "The",
   every character shifted by 29), or into control and private-use characters. It has letters enough to
   look read, and is not: the whole page is read, and **replaces** its text layer.
3. **Images on a page with text**: a page whose text layer is right but holds a table or chart as an
   image (its title and footnotes as text, its numbers in the picture). Only the images' areas are read,
   and their text is **added** after the text layer, which stays as it is, so quotes of its text still
   match it exactly.

core.page_text gives checks the text this makes (core.page_ocr.read_as says replace or add). 94% of the
picture pages in prod's results documents gave 200 letters or more, at about a second a page
(evals/research/undecided-2026-11.md); prod's dump of 2026-11-28 had about 5,100 text pages with images in
results summaries and 11,000 shift-garbled pages in study reports.

This runs where a file's text is read, in the same child process (trials/pages.py), and for files read
before it existed in `trialwatch pages ocr`. Without tesseract on the machine (`ocr_available()`),
nothing is looked at and the file is left for a later pass.
"""

import functools
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass

import pypdfium2
import pypdfium2.raw as pdfium_raw

# Fewer letters than this and a page's text layer may not be its content (checks/verify.py: MIN_LETTERS)
MIN_LETTERS = 200
# An image over this share of the page makes it a picture
IMAGE_SHARE = 0.3
# So many drawn shapes make a page a picture too (a chart, or text drawn as outlines): a blank page has
# none, a cover or a table's rules a few
DRAWN_SHAPES = 50
# How finely a page is drawn for OCR: 200 dots per inch reads table text as well as 300, in half the time
DPI = 200
# The most image pages of one file read by OCR (about a second each): a file's reading must end well
# within the time a child may take (pages.READ_TIMEOUT_SECONDS); the pages after them are left for the next
# pass (Looks.complete), which goes on from there
MAX_IMAGE_PAGES = 400
# The longest one page's OCR may take
PAGE_TIMEOUT_SECONDS = 120
# An image on a page with text is read by OCR when it is a table, chart or flowchart: at least this share of
# the page's width and of its height (a logo, signature or stamp is narrower or lower), and less of its area
# than IMAGE_MAX_AREA_SHARE (an image of the whole page under a text layer is a scan that already has its
# text, or a background). Prod's results summaries, 2026-11-28: 1,785 text pages with such an image, e.g.
# OCEANIC-AF's results tables (11-13% of the page) and patient-disposition flowcharts.
IMAGE_MIN_WIDTH_SHARE = 0.4
IMAGE_MIN_HEIGHT_SHARE = 0.05
IMAGE_MAX_AREA_SHARE = 0.8
# An image area is drawn this much larger on every side, so text at its edges is whole
IMAGE_MARGIN_POINTS = 4.0
# Text the images' OCR gives with fewer letters and digits than this is noise, and not added
MIN_IMAGE_TEXT = 10
# A text layer is garbled when more of its non-space characters than this are control, private-use or
# replacement characters
GARBLED_SHARE = 0.10
# The shift a font without a usable Unicode map gives its text in prod's study reports: "7KH" is "The"
CIPHER_SHIFT = 29
# A shifted page has almost no lower case (prod, 2026-11-28: with these rules 960 of 1,000 sampled shifted
# pages are found, and of 8,000 other pages only shifted ones lacking the sample's marker words)
MAX_LOWER_SHARE = 0.10
# Common words, in the languages of CTIS's documents, that say a text is words (the shift test)
COMMON_WORDS = re.compile(
    r"\b(the|and|of|to|in|with|for|was|were|is|on|by|patients?|subjects?|der|die|und|les|des|el|la|de)\b", re.IGNORECASE
)
# What OCR looks for in a file now: a file looked at for anything else is looked at again (core.file.ocr_looked_for)
LOOKS_FOR = "pictures; garbled text layers; images on text pages"


# How OCR's text joins a page's text layer (core.page_ocr.read_as)
REPLACES = "page"
ADDS = "images"


class Looks(dict):
    """What OCR made of a file's pages, by page number (Look); `complete` is False when MAX_IMAGE_PAGES cut
    it short: the pages after are not looked at yet, and the file is not marked as looked at for LOOKS_FOR,
    so the next pass goes on with them (it skips the pages stored)."""

    complete = True


@dataclass(frozen=True)
class Look:
    """What OCR made of one page: whether it is a picture (a page under MIN_LETTERS letters), the text it
    read (None: nothing to read), and how that text joins the text
    layer: REPLACES it (a picture, a garbled layer) or ADDS to it (the images of a page with text)."""

    is_picture: bool
    text: str | None = None
    read_as: str = REPLACES


def letters(text: str) -> int:
    """Letters in a text, as core.page counts them (its generated column `letters`)."""
    return len(re.sub(r"[^\w]|[\d_]", "", text))


def ocr_available() -> bool:
    return shutil.which("tesseract") is not None


@functools.cache
def extractor() -> str:
    """What core.page.extractor says of a page read by OCR: the engine and the renderer, with versions."""
    found = subprocess.run(["tesseract", "--version"], capture_output=True, text=True, check=False)
    first = (found.stdout or found.stderr).splitlines()
    version = "tesseract"
    if first:
        version = first[0].strip()
    return f"{version} (pypdfium2 {pypdfium2.version.PYPDFIUM_INFO}, {DPI} dpi)"


def pages_to_look_at(texts: Sequence[str]) -> list[int]:
    """The pages (1-based) whose text has fewer than MIN_LETTERS letters."""
    wanted = []
    for page_no, text in enumerate(texts, start=1):
        if letters(text) < MIN_LETTERS:
            wanted.append(page_no)
    return wanted


def is_garbled(text: str) -> bool:
    """The text layer is not words: too many control, private-use or replacement characters, or a shifted
    font's ("7KH SDWLHQWV" is "The patients": shifted back, it has many more common words)."""
    visible = re.sub(r"\s", "", text)
    if not visible:
        return False
    odd = len(re.findall(r"[\x01-\x08\x0e-\x1f\ue000-\uf8ff\ufffd]", visible))
    if odd > GARBLED_SHARE * len(visible):
        return True
    # a shifted font writes lower case as capitals and digits: a page of words has lower case, and a table of
    # capitals that shifting happens to turn into words ("OF", "IN") still has some
    ascii_letters = re.findall(r"[A-Za-z]", text)
    if not ascii_letters or sum(1 for c in ascii_letters if c.islower()) >= MAX_LOWER_SHARE * len(ascii_letters):
        return False
    shifted = "".join(chr(ord(c) + CIPHER_SHIFT) if 33 <= ord(c) <= 126 - CIPHER_SHIFT else c for c in text)
    found = len(COMMON_WORDS.findall(text))
    unshifted = len(COMMON_WORDS.findall(shifted))
    return unshifted >= 5 and unshifted > 3 * (found + 1)


def look_at_pages(
    content: bytes,
    texts: Mapping[int, str],
    languages: str,
    read_picture: Callable[[bytes, str], str] | None = None,
    skip: Collection[int] = (),
) -> Looks:
    """Each of these pages (number -> its text layer), but those in `skip` (looked at before): a picture,
    a garbled text layer or images on a page with text, and the text OCR reads of it (up to
    MAX_IMAGE_PAGES pages a file: then it stops, not complete, and the next pass goes on); a page with none of these is left out, but a page under MIN_LETTERS
    letters, which says whether it is a picture. `read_picture` turns a page or area drawn as a PGM image
    into text (default: tesseract; tests give their own)."""
    if read_picture is None:
        read_picture = tesseract_text
    looks = Looks()
    document = pypdfium2.PdfDocument(content)
    try:
        read = 0
        for page_no in sorted(texts):
            if page_no in skip or page_no < 1 or page_no > len(document):
                continue
            if read >= MAX_IMAGE_PAGES:
                looks.complete = False
                break
            page = document[page_no - 1]
            layer = texts[page_no]
            if letters(layer) < MIN_LETTERS:
                if not is_image_page(page):
                    looks[page_no] = Look(is_picture=False)
                    continue
                read += 1
                looks[page_no] = Look(is_picture=True, text=clean(read_picture(page_picture(page), languages)))
                continue
            if is_garbled(layer):
                read += 1
                looks[page_no] = Look(is_picture=False, text=clean(read_picture(page_picture(page), languages)))
                continue
            areas = image_areas(page)
            if not areas:
                continue
            read += 1
            parts = []
            for area in areas:
                found = clean(read_picture(page_picture(page, area), languages)).strip()
                if len(re.sub(r"[^\w]", "", found)) >= MIN_IMAGE_TEXT:
                    parts.append(found)
            if parts:
                looks[page_no] = Look(is_picture=False, text="\n".join(parts), read_as=ADDS)
            else:
                # read, nothing in it: looked at all the same (a later pass does not read it again)
                looks[page_no] = Look(is_picture=False)
    finally:
        document.close()
    return looks


def read_page(content: bytes, page_no: int, languages: str) -> str:
    """The text OCR reads from the picture of one whole page (1-based), whatever its text layer holds."""
    document = pypdfium2.PdfDocument(content)
    try:
        return clean(tesseract_text(page_picture(document[page_no - 1]), languages))
    finally:
        document.close()


def image_areas(page: pypdfium2.PdfPage) -> list[tuple[float, float, float, float]]:
    """The areas (left, bottom, right, top, in points) of a page's images that may hold a table, chart or
    flowchart (IMAGE_MIN_WIDTH_SHARE, IMAGE_MIN_HEIGHT_SHARE, IMAGE_MAX_AREA_SHARE), overlapping ones as
    one, top to bottom as the page is read."""
    width, height = page.get_size()
    boxes = []
    for image in page.get_objects(filter=[pdfium_raw.FPDF_PAGEOBJ_IMAGE], max_depth=3):
        left, bottom, right, top = image.get_bounds()
        wide, high = right - left, top - bottom
        if wide < IMAGE_MIN_WIDTH_SHARE * width or high < IMAGE_MIN_HEIGHT_SHARE * height:
            continue
        if wide * high >= IMAGE_MAX_AREA_SHARE * width * height:
            continue
        left, bottom = max(0.0, left - IMAGE_MARGIN_POINTS), max(0.0, bottom - IMAGE_MARGIN_POINTS)
        right, top = min(width, right + IMAGE_MARGIN_POINTS), min(height, top + IMAGE_MARGIN_POINTS)
        boxes.append((left, bottom, right, top))
    merged: list[tuple[float, float, float, float]] = []
    for box in sorted(boxes, key=lambda b: (-b[3], b[0])):
        for index, other in enumerate(merged):
            if box[0] < other[2] and other[0] < box[2] and box[1] < other[3] and other[1] < box[3]:
                merged[index] = (
                    min(box[0], other[0]),
                    min(box[1], other[1]),
                    max(box[2], other[2]),
                    max(box[3], other[3]),
                )
                break
        else:
            merged.append(box)
    return sorted(merged, key=lambda b: -b[3])


def is_image_page(page: pypdfium2.PdfPage) -> bool:
    """The page is a picture: an image (or images together) covers more than IMAGE_SHARE of it, or it is
    drawn with at least DRAWN_SHAPES shapes, as a chart is or text drawn as outlines (re-rendered or
    redacted reports have whole pages of text with no text layer and no image)."""
    shapes = 0
    for _ in page.get_objects(filter=[pdfium_raw.FPDF_PAGEOBJ_PATH], max_depth=3):
        shapes += 1
        if shapes >= DRAWN_SHAPES:
            return True
    width, height = page.get_size()
    covered = 0.0
    for image in page.get_objects(filter=[pdfium_raw.FPDF_PAGEOBJ_IMAGE], max_depth=3):
        left, bottom, right, top = image.get_bounds()
        covered += max(0.0, right - left) * max(0.0, top - bottom)
    return covered > IMAGE_SHARE * width * height


def page_picture(page: pypdfium2.PdfPage, area: tuple[float, float, float, float] | None = None) -> bytes:
    """The page, or one area of it (left, bottom, right, top, in points), drawn in grey at DPI, as a PGM
    image (which tesseract reads without other libraries)."""
    crop = (0, 0, 0, 0)
    if area is not None:
        width, height = page.get_size()
        left, bottom, right, top = area
        # pypdfium2 crops by how much to cut off each side: left, bottom, right, top
        crop = (left, bottom, width - right, height - top)
    bitmap = page.render(scale=DPI / 72, grayscale=True, crop=crop)
    width = bitmap.width
    stride = bitmap.stride
    pixels = bytes(bitmap.buffer)
    rows = []
    for y in range(bitmap.height):
        rows.append(pixels[y * stride : y * stride + width])
    return f"P5\n{width} {bitmap.height}\n255\n".encode() + b"".join(rows)


def tesseract_text(picture: bytes, languages: str) -> str:
    """Tesseract's text of a picture, one thread (several files are read at once, each in its process)."""
    environment = dict(os.environ)
    environment["OMP_THREAD_LIMIT"] = "1"
    found = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", languages, "--psm", "3"],
        input=picture,
        capture_output=True,
        env=environment,
        timeout=PAGE_TIMEOUT_SECONDS,
        check=False,
    )
    if found.returncode != 0:
        raise RuntimeError(f"tesseract failed: {found.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return found.stdout.decode("utf-8", "replace")


def clean(text: str) -> str:
    """As page text is stored (trials/pages.py): no NUL characters, which Postgres text can't hold."""
    return text.replace("\x00", "")

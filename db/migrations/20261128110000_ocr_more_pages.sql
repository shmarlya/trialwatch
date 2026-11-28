-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- OCR now reads three kinds of page (trials/ocr.py): a picture (under the readable letters), a page whose text
-- layer is garbled (a font without a usable Unicode map), and the images on a page with text (a table or chart
-- as a picture). read_as says how its text joins the text layer: 'page' replaces it (a picture, a garbled
-- layer), 'images' is added after it (the layer stays as it is, so quotes of it still match it exactly).
-- is_picture still says whether a page under the readable letters is a picture; a garbled or text page is not.
ALTER TABLE core.page_ocr ADD COLUMN read_as text NOT NULL DEFAULT 'page' CHECK (read_as IN ('page', 'images'));
ALTER TABLE core.page_ocr DROP CONSTRAINT page_ocr_check1;
ALTER TABLE core.page_ocr ADD CONSTRAINT page_ocr_images_have_text CHECK (read_as = 'page' OR text IS NOT NULL);

-- What OCR looked for when it looked at this file (trials/ocr.LOOKS_FOR): a file looked at for less is looked at
-- again, for its pages not looked at yet. The files looked at before this column: pictures only.
ALTER TABLE core.file ADD COLUMN ocr_looked_for text;
UPDATE core.file SET ocr_looked_for = 'pictures' WHERE ocr_at IS NOT NULL;

-- Each page's text as checks read it: OCR's text instead of the text layer (read_as 'page'), or after it
-- ('images'), else the text layer; its search words and letters likewise
CREATE OR REPLACE VIEW core.page_text AS
SELECT p.file_sha256, p.page_no,
       CASE WHEN o.text IS NULL THEN p.text
            WHEN o.read_as = 'images' THEN p.text || E'\n' || o.text
            ELSE o.text END AS text,
       coalesce(o.extractor, p.extractor) AS extractor,
       CASE WHEN o.text IS NULL THEN p.tsv
            WHEN o.read_as = 'images' THEN p.tsv || o.tsv
            ELSE o.tsv END AS tsv,
       CASE WHEN o.text IS NULL THEN p.letters
            WHEN o.read_as = 'images' THEN p.letters + o.letters
            ELSE o.letters END AS letters,
       o.is_picture
FROM core.page p
LEFT JOIN core.page_ocr o ON o.file_sha256 = p.file_sha256 AND o.page_no = p.page_no;

-- migrate:down
SET LOCAL trialwatch.actor = '1';

CREATE OR REPLACE VIEW core.page_text AS
SELECT p.file_sha256, p.page_no,
       coalesce(o.text, p.text) AS text,
       coalesce(o.extractor, p.extractor) AS extractor,
       CASE WHEN o.text IS NOT NULL THEN o.tsv ELSE p.tsv END AS tsv,
       CASE WHEN o.text IS NOT NULL THEN o.letters ELSE p.letters END AS letters,
       o.is_picture
FROM core.page p
LEFT JOIN core.page_ocr o ON o.file_sha256 = p.file_sha256 AND o.page_no = p.page_no;
ALTER TABLE core.file DROP COLUMN ocr_looked_for;
ALTER TABLE core.page_ocr DROP CONSTRAINT page_ocr_images_have_text;
-- rows of garbled or text pages are no pictures: they go, as nothing before this read them
ALTER TABLE core.page_ocr DISABLE TRIGGER page_ocr_never_changes;
DELETE FROM core.page_ocr WHERE read_as = 'images' OR (text IS NOT NULL AND NOT is_picture);
ALTER TABLE core.page_ocr ENABLE TRIGGER page_ocr_never_changes;
ALTER TABLE core.page_ocr ADD CONSTRAINT page_ocr_check1 CHECK (text IS NULL OR is_picture);
ALTER TABLE core.page_ocr DROP COLUMN read_as;

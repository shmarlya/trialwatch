# Automated checks

A check judges whether a trial's results are reported completely. Every judgement without an error is published
with its full trace ([ADR-007](adr/ADR-007-public-and-staff-data.md)).
There is one check, the **evidence check**: a model finds and quotes evidence, code checks the quotes, rules
decide ([ADR-004](adr/ADR-004-generic-check-requirements-as-data.md)). It asks one set of questions, the 24 items
of Annex IV of the Clinical Trials Regulation ([ADR-011](adr/ADR-011-one-check-the-24-items.md)). Bruckner et al.'s due-date rules are code too,
but they only build the gold data ([below](#due-date-rules)). Not built yet: the reviewers' per-part checks, the
Europe PMC connector, the publication finder and the outcome-switch detector.

```mermaid
flowchart TB
    ctis["CTIS<br>trials + results PDFs"] --> adapters["Source adapters<br>CTIS · manual uploads"]
    epmc["Europe PMC<br>publications (planned)"] -.-> adapters
    worker["Worker · job registry (jobs/tasks.py)<br>refresh = sync → transfer → annotate → check"] -- "runs" --> adapters
    adapters --> ingest["trials/ingest.py<br>one ingest for every source"]
    ingest --> core["Central model (core)<br>trials · records · documents · files + page text<br>sponsors · locations · profile"]
    core --> evidence["Evidence check<br>requirement set + model + quote verify + rules"]
    core --> search["Patient search /find<br>search.document · AI tags (annotate)"]
    core -.-> finder["Publication finder,<br>outcome-switch detector (planned)"]
    evidence <--> llm["llm.call → Claude API<br>one core.llm_call row per call<br>priced from prices.json · monthly cap"]
    search <--> llm
    evidence --> judgements["checks.judgement<br>label · answers · steps<br>published as the run finishes;<br>staff may withdraw"]
    finder -.-> judgements
    judgements --> web["Web interface<br>public: home + charts, trials, /find<br>staff: workflow, sources, jobs, gold<br>admin: users, spend, Grafana"]
    judgements -.-> planned["MCP server for AI agents,<br>reports, e.g. Poland (planned)"]
    gold["Gold datasets<br>data/gold/ (Bruckner + due-date rules)<br>frozen CTIS snapshot"] --> gold_eval["Gold evaluation in CI<br>gates: evals/gates/"]
    judgements -- "read as the reviewers' label<br>gold/readings/" --> comparison["Compared with people<br>/comparison, staff only for now"]
    gold --> comparison
    worker -. "OTLP" .-> otel["OpenTelemetry → Grafana<br>traces · metrics · logs · report.* views"]
    web -. "OTLP" .-> otel
```

## How the evidence check judges a trial

```mermaid
flowchart TB
    ready["A trial whose evidence is ready<br>every source complete and current"] --> questions["Questions<br>from the requirement set and the registered items,<br>e.g. one per primary endpoint"]
    questions --> pages{"method"}
    pages -- "text" --> retrieval["Pages<br>documents of ≤ 150 pages whole,<br>longer ones searched per question"]
    pages -- "files" --> whole["The summary's PDF sent whole"]
    retrieval --> model_call["Model call (Claude)<br>finds and quotes evidence,<br>or answers don't know"]
    whole --> model_call
    model_call --> verify["Verify quotes<br>on or near the cited page, as whole words"]
    verify --> widen{"answered from<br>retrieved pages only?"}
    widen -- "unanswered, or not reported" --> again["Ask again with every page,<br>in parts when they are too long"] --> verify
    widen -- "settled" --> second{"undecided<br>by the rules?"}
    second -- "yes, once" --> pictures["Second try<br>only the open questions, with up to 30 pages<br>of the PDF itself"] --> verify
    second -- "no" --> last["Read last, part by part<br>study reports, for what the summary lacks"]
    last --> rules["Rules of the requirement set<br>count_stated · statement_present · numeric_result"]
    rules --> judgement["Judgement<br>every item's answer, the share reported in full,<br>and the trace"]
    judgement --> published["Published"]
```

- **Ready evidence only.** A check reads a trial only when every source that holds it gave its evidence
  completely and nothing changed at the source since (see [Sources](sources-and-gold.md#evidence-state)). A stale
  trial is transferred again first, so a sponsor's corrected document is never judged by its old copy; the CLI,
  the web interface and the jobs refuse the others and say why.
- **Setup.** A check runs with a named setup, `--config` (default `annex-iv`): a file in
  `src/trialwatch/checks/configs/` holding the model and its effort (how hard it thinks: low … max), the system
  prompt, the requirement set, the check method and the retrieval settings. `check configs` lists them, the web
  forms offer them by name, and every run records the setup's name and every value it used, so editing a file
  never changes what an earlier run says. Trying other settings means adding a setup file (`whole-files` sends
  the results summary's PDF whole).
- **Requirement set.** What a trial must report and how "enough" is decided, as data:
  `src/trialwatch/checks/requirement_sets/annex-iv.json`, read by `checks/requirements.py`. It names the
  document kinds to read, the requirements (a question, or one per registered item such as each primary endpoint,
  with search hints and a rule type), the parts they count towards, and its labels: tried in order, the first
  whose condition on the parts holds (`when_any`, `when_all`; the last has none), each saying what it means next
  to a gold label (`accusation`, `clears` or `open`). Answer kinds besides `numeric_result` count as reported
  (`reported_kinds`: `partial_result`, data for some of an endpoint's components, as the gold reviewers count
  it), mean "not reported" (`not_reported_kinds`) or take the question out of the judgement (`left_out_kinds`:
  `not_conducted`, a result of a stage of the trial that never started or enrolled nobody, counts neither for nor
  against the trial; with no endpoint left, the trial is undecided). The last two are asked again with every page
  when first seen on retrieved pages. The web interface's Requirements page shows every set.
- **The 24 items of Annex IV.** The set asks a results summary for each of the 24 items that Annex IV of the
  Clinical Trials Regulation lists, then the trial's study reports for what the summary lacks (below, "Study
  reports, read last"). Each item is a part, so the set has `item_answers`: a part is `reported`, `partly reported` (something the item
  asks for is missing, not all of it), `missing`, `not applicable` or `undecided`.
  - **The trial's result** is the percentage of its items reported in full, among those with a decided answer
    (`checks.items_reported`); undecided items and those that don't apply are left out. The pages show only this
    percentage, with the number of items not settled next to it.
  - **Its label** (`complete`, `incomplete`, `undecided` or `nobody took part`) is stored for the rules, the logs
    and the metrics. The pages show one of them only: a trial in which nobody took part has no percentage.
  - **Nobody took part** (`when_zero` in the set's labels): most items make no sense for such a trial, so the
    reports count it apart. A verified quote gives zero as the number of people recruited, in a number or in words
    ("no patients were enrolled"). Words about one country, phase or group of people ("not initiated in Poland")
    don't count, and words count only when no other quote counts people who took part; people who were only
    screened did not.
  - An item that asks for several facts has a question for each. A question about something a trial may not have (a
    period before the assignment to a group, other baseline characteristics, background treatment) is `optional`:
    nothing found in the whole document is not applicable. The secondary endpoints are asked about one by one, and
    only when the trial registered some (`only_with`).
  - Annex IV says little about what each item needs, so the questions are our reading of it; reviewers' answers
    exist for two of them ([the comparison](#compared-with-people)).
- **System prompt.** `src/trialwatch/checks/prompts/evidence.md`. It names no registry, document type or
  regulation; the trial, its documents and the questions are given per call from data, each fenced in tags. Text
  in a PDF that looks like one of those tags (`<page`, `</document`) has its `<` replaced, so a document can't end
  its page early and speak to the model as if it were our instructions.
- **No versions before production.** One current text of each prompt, setup and requirement set; every run
  stores the exact texts it used with their sha256, and the fingerprint of the code that ran (`params.code`,
  `fingerprint.py`), so an earlier run always shows its own. The refresh checks every ready trial with today's
  code and texts (ADR-010). A request the model was already asked, exactly (its custom id, the sha256 of what is
  sent), is answered from its recorded call (`llm.RecordedAnswers`): an unchanged trial, or one whose answers are
  only read or judged differently, costs nothing. A judgement identical to the trial's current one (label,
  parts, inputs and every answer) is confirmed (`checks.confirmation`) instead of saved again; the trial page
  shows when it was last checked (`judgement_current.checked_at`). A person's check, and repeated checks
  (`--repeat`), ask the model anew and save every judgement.
- **Method.** `text`: the documents' extracted page text, searched per question with the words of the
  requirement's hints and of the registered item (Postgres full-text search, `checks/retrieval.py`). Each
  page's rank is multiplied by its document's weight, from the setup's `document_weights`: rules by kind
  and title, the first that matches (1 when none does), so a document that repeats an endpoint's words without its
  result can't crowd out the one that reports it; each retrieval hit in the trace shows its weight.
  `files`: the file of each document read first sent whole, so the model also reads scanned pages and charts; what is
  read last (study reports, too large for that) is read by its page text here too. Both use the same requirement set, prompt, answer format, quote verification (against the page text), rules, tables and trace.
- **Verified quotes only.** A quote counts only if it is at least 10 characters long and found on the page it
  cites as whole words, ignoring case, spacing, dash and quote-mark variants and line-end hyphens
  (`checks/verify.py`). Spacing inside words and numbers is ignored too (a table cell's text comes out of the PDF
  broken across lines), as long as the quote starts and ends on the page's word edges. A quote found not on the
  cited page but up to 2 pages from it in the same document counts, and the evidence names the page it is on (the
  verification trace keeps the cited one as `cited_page`).
  A result the model copied with a few words changed ("95% CI" for "95% confidence interval (CI)") counts when
  its numbers, at least 3, stand on the cited page in the same order with no other number between them, among at
  least 90% of its words.
  A shorter quote counts only when it is the result cell of a table with at least 3 digits ("72.8 74.2",
  "DCR 80.0%") for a registered endpoint: it must occur exactly once on the cited page, as whole words and
  numbers, with at least half of the endpoint's words (of 4 letters or more) above it on that page or the one
  before, and no other endpoint of the trial fitting that text better. A quote that is not accepted says why:
  it is not on the page, or too short and not tied to the endpoint.
  A participant count may leave out the people it counts ("Belgium: 36") when the page names them right before or
  after it ("Number of subjects enrolled").
  A trial of which nothing can be read (every results file broken, no text even after OCR, or the model refuses it)
  counts as not reported in every item, and its page says why; an outage never gives that result
  ([ADR-012](adr/ADR-012-no-person-in-a-run.md)).
  A page counts as read only if its text holds at least 200 letters: on a scanned page "not found"
  can't mean "not reported". OCR reads what the text layer lacks ([Sources](sources-and-gold.md#trials-identity-and-documents)):
  - a picture page (a scan, a results table saved as an image, a chart) is read whole;
  - a garbled text layer (a shifted font, control characters) is read whole, instead of the layer;
  - the table or chart images on a page with text are read, and added after its text.

  Checks read that text (`core.page_text`). A page under 200 letters that is no picture (a cover, contents or
  signature page) has no other text than its own, so it counts as read. A page OCR has not looked at (a file of
  over 1,000 pages) or a picture it could not read still counts as unread; the setup allows a few (`unreadable_pages_allowed`, 1 by default): with at most
  that many such pages, and at least one readable one, answers from every page still count as the whole
  document. The trial page shows which pages had no text. Documents of a few words and nothing else ("The trial ended
  before any patient was included") are asked about too, once OCR found no page of them is a picture.
- **An answer cut off.** With many registered end points an answer can reach the setup's `max_tokens`, its thinking
  included. It is no answer; the same questions are asked once more with twice the room (call 4 on the trial page;
  for a part of a long document, the call after it).
- **Don't know, and widening.** The model may answer `dont_know` (stored as `checks.answer.found` NULL) when it
  can't tell. A question not answered from retrieved pages, or an endpoint found there only as not reported, is
  asked again with every page, so a retrieval miss never becomes "not reported". Pages too long for one request
  are read in parts (next). What the rules still can't settle is **undecided**, never a guess.
- **Long documents, part by part.** Documents with more text than one request takes (`max_text_chars`: 140,000
  characters; pages full of numbers come to 2 characters a token or less, and from 100,000 tokens on Haiku costs
  five times as much) are read in parts (`checks/parts.py`), at most `pages_in_parts` pages for a trial (600). The
  next part has the best pages of the search for the questions still open, with their neighbours, then the rest in
  order. Each question is sent with the passages found for it so far, in the documents read before and in the parts, so
  an answer spread over two of them can be put together, and it is asked until the rules settle it as reported. The
  best answer of all parts counts: a result, then a partial result, then a passage that leaves the question out
  ("this stage never started": a later part may still have the result), then another passage, then "don't know". "Not found" is the whole document only when every page was read. Each part is a
  request, so in batches a round, of its own.
- **Study reports, read last.** A requirement set may name document kinds to read after the others (`read_last`),
  part by part and only for what the others don't report. The 24 items do so with study reports: Annex IV is about
  the results summary, and an answer found only in a study report counts and is labelled so ("from the study
  report"; "found only in a study report" in the rule of its trace). Also asked are the questions about something a
  trial may not have (a period before assignment, say) that the summary has nothing on. Nothing found there changes
  nothing: what the summary lacks stays missing, whether or not every page of the report was read. When a request
  fails the trial fails, as in widening: calling an answer missing would pass a failed call off as a search. Its
  earlier result stays, and the next refresh asks again only what failed. A trial with no summary is judged on its
  study report alone. Study reports get no second try with PDF pages. The trial page says that the study report was
  searched only when pages of it were read.
- **Second try, with the PDF pages.** Before a question is left undecided, it is asked once more with the pages
  themselves, cut out of the PDF (`checks/second_try.py`, setup value `second_try_pages`: 30 by default, 0 for
  none), so the model also sees tables whose text came out in pieces, charts and blacked-out results. A trial of
  up to 30 pages is sent whole; of a longer one, the page its first answer cited with its neighbours, then the
  best pages of the search. A quote is checked against the page's text as always; when the text lacks it, OCR
  reads the page's picture, and a quote both the model and OCR read counts, marked "read from the page's picture".
  When one look found a passage and the other none, or the call fails, the first answer stays. "Not found" means
  "not reported" only when every page of the trial was sent. It is asked in a batch of its own.
- **Refusal fallback.** If the model's safety checks decline a request, the API may re-run it on another model
  Anthropic recommends; the answer records which model served it.
- **Trace.** Every step of judging one trial in one run is stored in order (`checks.step`): the questions, the
  documents and pages read, retrieval (terms, ranks, snippets), each model call (what was asked; the call
  itself, the request exactly as sent, the model that answered, tokens, time and its raw answer, is its
  `core.llm_call` row, which the step names), quote verification and the rules (how each part was set: the
  judgement's trace). The system prompt is stored once per run.
- **Runs are versions.** Each run (`checks.run`) adds new rows, never updates; `checks.judgement_current` shows
  the newest judgement per trial and requirement set. A judgement is **outdated** when a document version it read
  was replaced or unlinked, a document of the kinds its set reads was linked since, or another record of the trial
  came in after its run started. It still shows, marked outdated; check the trial again. A run whose process died
  is closed as failed by the next run (an advisory lock is held while it is alive).

## Publication

Every judgement without an error is published by its run as the run finishes (also when it stopped part-way),
whatever it found; nobody publishes by hand and nothing waits for review.

A moderator or admin may withdraw a published judgement with a reason (`judgement.withdraw`); it stays public,
marked withdrawn with that reason and the date. An admin can also set a whole trial to pending, which hides it from
the public until an admin shows it again ([ADR-013](adr/ADR-013-pending-trials.md)). No run needs either step.

**What the public sees** (`view.published`):
- **The home page:** the search for trials that recruit now; when the last scheduled run was and the next is due
  (which run it was and how it ended is shown to staff only);
  and how much the model calls have cost so far.
- **Checked trials** (`/checked`): the table of trials with a published result (when it was checked and
  published, by which model) and its share of items reported, searchable by identifier, title or sponsor and filtered
  by country, city, registry status and the day it was checked. Above it: what the percentage and every flag and
  column mean.
- **Reports** (`/reports`, which opens the 24 items):
  - **the 24 items** (`/reports/items`): how many summaries hold every item, which items are missing most often, and
    each trial's missing items, by EU/EEA country with its national regulators;
  - **by country:** a world map coloured by the average share of items that a country's trials report (svgMap,
    vendored under `web/static/vendor/`, with emoji flags so nothing is fetched from another site), every country in
    a table, and each country's sponsors and trials;
  - **by sponsor:** every primary sponsor, and each sponsor's countries and trials, in one country or all.

  Counts are each trial's current published result, withdrawn ones and pending trials left out (`db/reports.py`, `web/reports.py`).
  Countries are matched to the map by `geo/countries.py` `map_code` (`geo/world.json`, written from svgMap by
  `tools/world_names.py`).
- **The FAQ** (`/faq`).

From the table, a trial with a published judgement: where it runs
(each site with its city and postcode, by country, with the trial's status there; never the people at a site) and
how its evidence was collected, as staff see it: the questions, the pages searched and read, the system prompt
and the exact message sent, the model's raw answer, each quote checked against its page, and the rules that
decided; with that run's page, the prompts, the requirement sets and the documents it quotes. Judgements of a run
still going or one that failed, costs, staff names, sources and transfers stay with staff. Recruiting trials have
public pages of their own ([search](search.md), ADR-008).

## Compared with people

**Hidden for now** (2026-12-27): `/comparison` opens for staff only, and no page links to it. It covers two of the 24
items, so its share of agreement doesn't say how many of our answers are right.

The reviewers of a gold dataset answered a few questions of their own, not the 24 items. Bruckner et al.'s: how many
people took part, a result for every primary endpoint, and whether the trial enrolled nobody. Theirs follow from
answers the check already has, so nothing is asked twice. A **reading** (`gold/readings/<name>.json`, the name a
dataset gives as its `requirements`) says how: which requirement each part follows from (reported, also in part, is
yes; missing is no) and which label the parts give, `full`, `not full` or `undecided`. The comparison page, the
staff's gold pages, `gold compare` and the gold evaluations all score that label
([ADR-011](adr/ADR-011-one-check-the-24-items.md)).

## Due-date rules

`src/trialwatch/gold/converters/due_date.py`: Bruckner et al.'s rules for which trials are due and whether results came on
time, in plain code, no model. `tests/test_due_date.py` checks that they reproduce all 277 of their verdicts from
their files in `data/bruckner/`.

## Running a check

```bash
uv run trialwatch check evidence --all --dry-run
```

`check evidence CT…` checks named trials, `--all` every trial whose evidence is ready; without `--dry-run` it calls
the model (`ANTHROPIC_API_KEY` from `.env`). On the web interface, model checks start as dry runs: untick "dry
run" to send. A trial can be checked again, also with another setup to compare runs. The refresh checks,
with the default setup, the trials never judged or whose judgement is outdated ([operations](operations.md#jobs-the-worker-and-the-refresh)).

The command line, the worker's check job and the gold evaluation all run a check the same way (`run` in
`checks/evidence.py`), and a dry run shows the same preview everywhere.

**In batches** ([ADR-009](adr/ADR-009-model-calls-in-batches.md)). A setup's `mode` says how its calls go: `batch`
(every setup today) sends them as an Anthropic Message Batch, at half price, answered within 24 hours (usually
within the hour); `direct` calls the model at once, at list price. A check job in batch mode goes in rounds
(`run_batched`): it sends the first call of every trial in one batch and waits (job and run status `waiting`)
while the worker does other jobs; once Anthropic has answered, it goes through its trials again with the batch's
answers in place of the model (`llm.BatchReplay`), so each trial is judged by the same steps as a direct check.
A trial whose widening call is still unanswered goes into a second batch, and its second try into a third. A round
with many PDF pages goes in several batches, each sent as soon as 50 MB of requests wait (`batching.MOST_KEPT_BYTES`),
so that they never fill the worker's memory. A refusal in a batch is asked again
directly, with the server-side fallback (batches can't ask for it), once: its answer is kept with the refusal's
call. A request a batch did not answer (errored, expired) is sent again, three times in all, then fails its trial
with an error a later attempt tries again. Every answer is recorded in `core.llm_call` when its batch is collected
(it is billed, whatever becomes of its trial), and a trial that uses it brings that row up to date: nothing billed
goes unrecorded, nothing is recorded twice. A trial whose evidence changed between rounds asks anew. A run waiting on
a batch publishes nothing yet: its judgements go public when it ends. A run taken back whose prompt, requirement set,
model or effort is no longer the setup's ends (stopped), and a new one starts. On the site, tick "now, at list price" for a check you want answered at once;
on the command line, `--direct` (`--batch` waits here for the batches). Only what happens to a trial whose evidence
is not complete and current differs, by who chose it: a trial a person asked for is refused before anything is sent,
with why; a trial TrialWatch chose (the refresh) or a gold evaluation took is left out, and the run's summary says
why. With no trial left, no run is started.

## Code

| Where | What |
|---|---|
| `checks/evidence.py` | the evidence check's one entry point, `run` (the command line, jobs and gold evaluations all use it), and `check_trial`'s steps: gather, questions, ask, verify, judge, save |
| `checks/ask.py` | the request of a call (page text or whole files, one skeleton) and the answers by key |
| `checks/trace.py` | the trace steps a trial's page shows |
| `checks/retrieval.py` | full-text search per question |
| `checks/verify.py` | quote verification, readable pages |
| `checks/requirements.py`, `requirement_sets/` | requirement sets and their rules |
| `checks/settings.py`, `configs/` | setups |
| `checks/prompts/` | the system prompts and loading them |
| `llm.py` (shared) | the model call and its cost; Message Batches: sending, asking about, reading their answers (`BatchReplay`) |
| `batching.py` (shared) | a run's rounds of batches: collecting and recording their answers, settling a run that ends early, the cost estimate checked against the cap, sending |
| `checks/routes.py`, `checks/views.py` | the run, prompts and requirements pages, withdrawing a judgement; the trace as the trial page shows it |
| `gold/readings/`, `gold/compare.py` | our answers read as the reviewers' questions and label, and scored |
| `gold/converters/due_date.py` | due-date rules (the Bruckner converter uses them) |
| `db/checks.py` | their SQL |

## Tables

```mermaid
erDiagram
    direction LR
    run["checks.run"]
    answer["checks.answer"]
    judgement["checks.judgement"]
    step["checks.step"]
    trial["core.trial"]
    version["core.document_version"]
    llm_call["core.llm_call"]
    run ||--o{ answer : "per trial and question"
    run ||--o{ judgement : "per trial"
    run ||--o{ step : "trace"
    trial ||--o{ judgement : "judged"
    version ||--o{ answer : "quoted from"
    run ||--o{ llm_call : "model calls"
    step |o--o| llm_call : "a call step names it"
```

| Table | What it holds |
|---|---|
| `checks.run` | one check run: who ran it, model, effort, prompt and requirement set (name, sha256, text as sent), params (method, top_k, mode, …), status (running, waiting on a batch, succeeded, failed, stopped) and why it ended early, counts, job; its tokens and cost are its calls' (`core.llm_call`) |
| `checks.answer` | each question a run asked about a trial (`B1:recruited`, `D2:<registered id>`, …): the registered item it is about, the pages shown, whether it was asked again with every page; and the model's answer, if it gave one (`evidence_id`, which the rules trace names): found (true, false, NULL = don't know), kind (numeric_result, narrative_only, chart_only, redacted, not_analysed, not_conducted, partial_result, other), the quote, document version, file sha256 and page, and whether the quote is really on that page |
| `checks.judgement` | the rules' verdict per trial per run: label (complete, incomplete, nobody took part, undecided; NULL only with an error), parts by name (each item's answer), the rule and evidence behind each, the inputs read (trial record, document versions), the models that served it (its rules' trace is its rules step; its tokens and cost its calls'); `agreement`, how often its kind agreed with gold labels, only on judgements made before ADR-011; and its withdrawal by staff (at, by, the reason shown to all; audited) |
| `checks.step` | the trace of one trial in one run: questions, pages, retrieval, call (naming its `core.llm_call`), widening, second_try, verification, rules, error, each with its data |
| `checks.confirmation` | a run that judged a trial exactly as its current judgement, with no new model call: that judgement is current from the confirming run's start |
| `checks.judgement_current` (view) | the judgement each trial shows, to staff and the public alike: the newest successful one per requirement set from a run that has ended (public from then: `published_at`), when it was last made or confirmed (`checked_at`, `confirmed_by`), whether it is outdated since, and its withdrawal; it reads which one that is from `checks.judgement_latest` |
| `checks.judgement_latest` | which judgement is current per trial and requirement set, kept by triggers as a run finishes (or a judgement is added to a finished run), so a page finds it by index instead of sorting every judgement |
| `checks.reported_trial`, `_country`, `_sponsor` (materialized views) | what the public reports count: each checked trial's current result and share of items reported, not withdrawn and its trial not pending, once in all, once per country it runs in (lower-cased: `key`) and once per primary sponsor; worked out again (`db/reports.refresh`, concurrently: pages keep reading) after each job, in the worker's housekeeping and a running job's heartbeat (so within a minute, even during a long job), and right after a withdrawal, a trial set to pending or shown again, or a sponsor added or removed on the site (all in one snapshot) |
| `checks.report_change`, `checks.report_refresh` | a row per statement that changed what the reports count since they were last worked out (added by triggers on runs, judgements, trials, locations, sponsors and organisations); and when they were last worked out, in how many ms |

## Claude API

`POST https://api.anthropic.com/v1/messages`, with the API key from `.env`: the page text or PDFs, the questions
and the system prompt. Anthropic only, through its SDK. In batch mode the same requests go to
`POST /v1/messages/batches` (without the `fallbacks` parameter, which batches refuse). Every call is a `core.llm_call`
row, its billed attempts priced ([spend](operations.md#spend)).

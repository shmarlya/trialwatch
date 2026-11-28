# ADR-010: One refresh for every trial; checks follow the code

**Status:** accepted · **Date:** 2026-11-28 · **Supersedes:** the refresh's choice of trials in ADR-009 and `jobs/refresh.py` · **Superseded by:** none

## Question

How does the weekly refresh choose its work, so that after it every trial is current with its source, its documents
and TrialWatch's code, prompts and requirement sets, whatever happened to the trial before?

## Context

The refresh chose trials by many rules, each reasonable alone (audit of the prod dump of 2026-11-28):

- transfer: new, list date moved, or failed (but not "stuck", 3 failed days)
- OCR: a time budget per refresh
- tags: untagged only
- check:
  - only trials never judged, outdated, or judged under another prompt or requirement set
  - not after a failure "on unchanged evidence" unless the error looked temporary
  - not while OCR was pending, nor while an earlier check job was open
  - held at the monthly cap until it allowed

Together they left half the checked trials on stale judgements. 801 trials failed on a rate limit whose stored error
text no rule recognised, and 55 scanned trials kept a failure that OCR had since made obsolete. Nothing re-checked a
trial after a change to the check's code (the count parser, quote verification, retrieval, OCR), so fixes reached
only trials whose evidence happened to change. Each rule's reason was cost: not paying twice for the same answer.

## Options

### A. One workflow for every trial; pay only for what the model is asked anew (chosen)

- **What it does:** every refresh transfers every listed trial (record fetched, new document versions downloaded),
  OCRs every file not yet looked at, tags every recruiting trial and checks every ready trial with today's code.
- **Why it's cheap:** a request already asked, exactly, is answered from its recorded call (`llm.RecordedAnswers`,
  by custom id, the sha256 of what is sent). An unchanged trial costs nothing.
- **What is saved:**
  - an identical judgement is confirmed (`checks.confirmation`), not saved twice;
  - a different one, from new evidence or new rules, is saved and published.
- **What it reports:** the last job of the refresh writes a currency report: every trial not current, by step and
  reason.

- **+** one rule, no state carried from earlier results; a code change reaches every trial at the next refresh
- **+** a change in how answers are read or judged costs nothing: no new request
- **–** every refresh re-runs retrieval for every ready trial, and fetches every CTIS record (hours, at 1 request/s)

### B. Keep the selection rules, add "judged by other code" (a fingerprint)

- **+** less work per refresh
- **–** keeps every rule that left trials behind; a fingerprint over source files changes on a comment, so it
  either re-asks everything or needs the request comparison of A anyway

### C. Re-check every trial at full price every week

- **+** simplest
- **–** pays for ~1,800 checks a week that give the same answer

## Criteria × options

| Criterion | A | B | C |
|---|---|---|---|
| Consistency | + every trial current, or named with why | – trials fall between rules | + |
| Cost | + only new requests | + | – full price weekly |
| Risk | 0 a recorded answer is reused only for a byte-identical request | – | + |
| Effort | 0 moderate | 0 | + |
| Time per refresh | – hours (records, retrieval) | + | – |

## Decision

We choose A. It makes "after the weekly job, every trial is up to date" a property that can be checked, and that
the report states (Consistency). Reusing recorded answers keeps the cost where B's would be (Cost).

## Consequences

**Easier:**
- A fix to the parser, verification or rules reaches every trial at the next refresh, without calling the model.
- Every check run records the code that judged it (`params.code`, `fingerprint.py`).
- A judgement shows when it was last checked (`judgement_current.checked_at`, `confirmed_by`).

**Harder:**
- A refresh takes hours.
- A change that alters every request (the prompt, the way the trial is described, retrieval) re-asks every trial
  once, within the cap.
- A trial the list says changed on the refresh's own day stays stale until the next refresh, because the list gives
  only the day of a change. The report names it.
- At the cap, the job that reaches it stops instead of waiting; the next refresh does the rest.
- An earlier check or tagging job still open fails the refresh's step loudly.

**Unchanged:**
- A person's check, and repeated checks measuring variance (`--repeat`), ask the model anew and save every
  judgement; only the refresh reuses (`reuse` in a check job's params).
- Retries within one refresh redo only what it has not done yet.

## Revisit when · Lab

**Revisit when:**
- a refresh no longer fits in a day;
- a provider makes the same request answer differently on purpose (then reuse hides it);
- sources other than CTIS make "fetch every record" expensive.

**Lab:**
- `tests/test_jobs.py`: every trial each refresh, an unchanged week asks nothing and confirms, a failed check is
  tried again, the cap stops.
- `tests/test_evidence.py`: recorded answers, confirmation, re-judging under other rules without a call.
- Prod dump of 2026-11-28, dry run of the check step (rolled back, nothing sent): see the session notes.

## Session notes

- **Dry run on the prod dump of 2026-11-28.** The check step was run with reuse over all 1,785 ready trials, with
  the model refusing every request, inside a transaction rolled back. It took 168 s of retrieval and rules.
  - 252 trials confirmed: unchanged, no call.
  - 1,527 trials needing a first call anew:
    - 801 judged by run 1: its direct calls recorded no custom id;
    - 621 of run 2's 622: the answer schema changed after it (22c6396), so every request differs;
    - 43 of run 3 and 7 of run 4: retrieval's document weights and OCR since;
    - 55 never judged: the "scanned PDF" failures OCR has since read.
  - 6 still without readable text.
  - The first refresh after this release re-asks those 1,527 once, about $15–25 at batch prices. Later refreshes
    ask only what changed.

- What counts as the same judgement: label, parts, trial record, document versions, and every question's answer
  as stored (found, kind, quote, document version, file, page, note, verified, widened).
- A judgement confirmed is current from the confirming run's start: OCR or a record fetched before that no longer
  makes it outdated.
- Only an answer without an error is reused. A refusal, a cut-short answer or a failed call is asked again.

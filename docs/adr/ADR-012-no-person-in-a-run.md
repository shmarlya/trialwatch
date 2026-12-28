# ADR-012: No person in a run; a trial that can't be read counts as not reported

**Status:** accepted · **Date:** 2026-12-28 · **Supersedes:** "left to a person" of ADR-001 and "stuck" transfers · **Superseded by:** none

## Question

What does a run do with a trial it can't read, when nobody looks at what it leaves?

## Context

- A weekly run ended "partial, 4 left to a person": three files (one that CTIS publishes cut short, two that run
  out of memory in OCR) and nothing a person could do about them.
- Trials whose only file is broken, or that the model refuses (2 of about 1,800), had no result and no explanation.
- A summary that nobody can open tells the public nothing, whosever fault it is.

## Options

### A. Keep a list for a person

- **+** no trial is judged unread
- **–** the list is the same every week, and every run looks as if it had failed

### B. Leave such trials without a result

- **+** nothing is said that was not read
- **–** the trial looks forgotten, and a sponsor who publishes a broken file is left out of the averages

### C. Every item counts as not reported, with the reason (chosen)

- **+** every trial with results documents has a result, and runs end by themselves
- **–** 0% for a trial that a person could perhaps read, among them the ones only our model refuses

## Criteria × options

| Criterion | Option A | Option B | Option C |
|---|---|---|---|
| Quality: is the result right? | 0 none given | 0 none given | – wrong for a trial only our model refuses |
| Clarity: what a reader sees | – nothing | – nothing | + 0% and why |
| Effort: people's time | – every week | + none | + none |
| Undo: how hard to reverse later | 0 | 0 | + the next run that can read it replaces it |

## Decision

We choose option C: clarity and people's time decided.

- **Not readable** means: every results document has a file that can't be opened, or no text even after OCR; or the
  model refuses the trial or gives no usable answer after the check's own second call. The judgement then has every
  item `missing` and says why (`checks.judgement.unread`); the trial's page shows it, and averages count it.
- **Some documents readable:** the trial is checked on those, and only what they lack counts as not reported.
- **An earlier result stays** while the trial's documents are the ones it was made from.
- **Never for a failure of ours:** an outage, a wrong key, the spending limit, a request the API takes for invalid,
  a document not read yet. Those trials are failed, and tried again.
- **A run** that met such files or trials succeeds, with a note that counts them. The next one tries them again.
- **Comparisons with people** leave these judgements out: they say nothing about how well we read.

## Consequences

**Easier:** "partial" and "failed" mean that something of ours went wrong.

**Harder:** a 0% can be our model's fault. The page says so, and readers will be able to report a wrong result.

## Revisit when · Lab

**Revisit when:** the model refuses more than a handful of trials; another model could then read them.

**Lab:** `tests/test_evidence.py` and `tests/test_parts.py` (each case that gives 0%, and those that never do).

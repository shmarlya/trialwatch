# ADR-011: One check, the 24 items; the reviewers' result is read from its answers

**Status:** accepted · **Date:** 2026-12-27 · **Supersedes:** the requirement set `eu-ctr-results` of ADR-004 and the agreement shown with each result of ADR-007 · **Superseded by:** none

## Question

TrialWatch checked every trial twice: once with three questions (how many people took part, a result for every primary
endpoint, did nobody enrol) and once for the 24 items of Annex IV, which hold the same questions. Do we need both?

## Context

- The three questions came first, to match Bruckner et al.'s reviewers (ADR-001). The 24 items were added on
  2026-12-24, next to them.
- Two checks meant two results for a trial ("full" on one page, "incomplete" on another), two jobs a week, two sets
  of pages and twice the model calls.
- What only the first check had: the comparison with people, and study reports (it read them, the 24 items don't).
- Measured on the 244 gold trials on `/comparison`, without a model call: "full" or "not full" worked out from the
  answers to the 24 items is the same as the first check's for 226 of 241. Against the reviewers the first check
  agrees on 169 of 188, the worked-out one on 170 of 190 (with "nobody took part" also understood in words).

## Options

### A. Keep both

- **+** nothing to do; study reports stay read
- **–** two results for one trial, which readers can't tell apart; every change is made and paid for twice

### B. One check, and the reviewers' label read from its answers (chosen)

How it works: only the 24 items are asked. A file, `gold/readings/<name>.json`, says which of the answers a dataset's
questions follow from, and which label they give.

- **+** one result per trial, one job, one set of pages; the comparison with people stays, as good as before
- **–** a trial with only a study report is not checked (about 180), until long reports can be read in parts

### C. One check, and no comparison with people

- **+** least code
- **–** no outside measure of our answers left

## Criteria × options

| Criterion | Option A | Option B | Option C |
|---|---|---|---|
| Quality: measured against people | 0 169 of 188 | 0 170 of 190 | – not measured |
| Cost: model calls | – twice | + once | + once |
| Clarity: one answer per trial | – two | + one | + one |
| Reach: trials checked | + with study reports | – about 180 fewer | – about 180 fewer |
| Undo: how hard to reverse later | 0 | + the old answers stay in the database, the set in git | 0 |

## Decision

We choose option B: clarity and cost decided, and the measure against people did not get worse.

- **The result** is a percentage: how many of the trial's items are reported in full. The reports by country and
  sponsor show the average. No page calls a trial complete, incomplete or undecided: one missing detail makes a
  summary incomplete, so nearly every trial (1,713 of 1,781) had the same word. The label stays stored, for the
  rules, the logs and the metrics.
- **Next to the percentage** stands how many items were not settled. A trial in which nobody took part has no
  percentage and says so.
- **The comparison** uses the reviewers' words, `full` and `not full`, and says that they cover two of the 24 items.
  An item partly reported counts as reported there, as the reviewers counted it. **Hidden from the public for now
  (2026-12-27):** the share of agreement on two items reads like the share of answers that are right, which it isn't.
  Staff can still open `/comparison`; no page links to it.
- **The agreement stored with each judgement** (ADR-007) goes: it measured two items, not the result it stood next to.
- **Earlier judgements stay** in the database with their trace, and their pages still open.

## Consequences

**Easier:** a change of the check is made, tested and paid for once; readers see one result.

**Harder:** a change of the wording of B1 or D2 changes the comparison too, so it needs the gold evaluation; the
baseline of the short evaluation was made with the three questions and must be accepted anew.

## Revisit when · Lab

**Revisit when:** a dataset asks something the 24 items don't hold.

**Study reports are read again:** the check looks in them for what a trial's summary lacks, part by part, and judges a
trial that has no summary on its report alone ([checks](../checks.md)). So the last drawback of option B is gone. Bruckner's
reviewers read only summaries, so they are compared with what our answers were without the study report
(`first_answer` in the rules' trace).

**Lab:** `tests/test_gold_readings.py` (what each answer gives) and the count above, on the published answers of
2026-12-27.

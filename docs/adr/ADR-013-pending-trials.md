# ADR-013: An admin can hide a trial while it is looked into

**Status:** accepted · **Date:** 2026-12-28 · **Supersedes:** ADR-007's rule that a published result never disappears · **Superseded by:** none

## Question

What does the public see of a trial while we look into whether what we show about it is wrong?

## Context

- Runs no longer leave anything to a person (ADR-012), so a wrong result stays until somebody notices it.
- Under ADR-007 staff can only withdraw a result: it stays public, marked, with the reason. A result that may accuse
  a sponsor wrongly is then still read, shared and counted while we look.

## Options

### A. Only withdraw, as before

- **+** nothing ever disappears
- **–** a wrong accusation stays readable while we look into it

### B. A pending status that hides the whole trial (chosen)

- **+** nothing wrong is read or counted meanwhile
- **–** staff can make a published result disappear

### C. Hide the result, keep the trial's other pages

- **+** patients still find a trial that recruits
- **–** what is wrong may be the trial's data itself, not the result

## Criteria × options

| Criterion | Option A | Option B | Option C |
|---|---|---|---|
| Harm: a wrong accusation public | – stays, marked | + hidden | + hidden |
| Openness | + everything stays | – a gap, which the page admits | 0 |
| Effort: build and explain | + none | 0 one rule for every page | – a rule per page |
| Undo | – can't be undone | + one click | + one click |

## Decision

We choose option B: harm decided.

- **What it hides:** the trial is in no list, search, number, average, report or public run page, and its documents
  on our site are closed (a document it shares with a trial still shown stays open). Its own address answers "This
  trial is being reviewed", without a result, and asks search engines not to keep the page.
- **Who:** only admins set it and end it (`trial.pending.set`). Staff see that it is pending, since when, by whom
  and why. The change history keeps every change.
- **No job ends it.** The weekly run goes on updating a pending trial, unseen.
- **Withdrawing stays,** for a result we know is wrong and want to explain in public.

## Consequences

**Easier:** a doubt can be acted on at once, and undone at once.

**Harder:** every new public query must leave pending trials out (`core.trial.pending_at IS NULL`).

## Revisit when · Lab

**Revisit when:** trials stay pending for long; a public count of pending trials could then keep us honest.

**Lab:** `tests/test_pending.py` opens every public page as a visitor, before, during and after.

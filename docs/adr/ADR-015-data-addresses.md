# ADR-015: Two read-only data addresses

**Status:** accepted · **Date:** 2026-12-28 · **Supersedes:** none · **Superseded by:** none

## Question

How does another program, such as an MCP server for AI assistants, get TrialWatch's data?

## Context

- Such a program runs apart from the site, so a fault in one does not stop the other.
- The site's database also holds what only staff see (ADR-007).
- What it needs first is public already: the search for trials that recruit, and the published result of a trial.

## Options

### A. The program reads the site's database

- **+** nothing to add to the site
- **–** each change of the tables can break it, and a mistake in it reaches everything, unpublished results too

### B. Two addresses that answer with JSON (chosen)

- **+** only what the public pages show can leave, through the same queries and the same sign-in chart
- **–** what they answer is a promise to other programs: change it only by adding to it

### C. The program reads the public pages

- **+** nothing to add to the site
- **–** every change of a page can break it

## Decision

We choose B. `/api/recruiting` takes the parameters of `/find`; `/api/results/<EU number>` gives the 24 items of a
trial's published result with their quotes. They are open to anyone, since the pages are. A pending trial (ADR-013)
is not found; a withdrawn result says that it was withdrawn and why, and nothing of what the check found. An
answer found only in the study report says so, as on the page. A search is as private as on `/find` (ADR-008).

## Consequences

**Easier:** another program needs no copy of our data.

**Harder:** the two answers can't change freely.

## Revisit when

A program asks so often that the site gets slow (then a limit or a key), or needs more than one trial's result at a
time.

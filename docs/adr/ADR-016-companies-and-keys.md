# ADR-016: Admins manage companies and their access keys on the site

**Status:** accepted · **Date:** 2026-12-29 · **Supersedes:** none · **Superseded by:** none

## Question

Where does an admin add a company whose programs may connect to TrialWatch, and give, replace or end its access key?

## Context

- Another program of ours, apart from the site, answers companies' programs (ADR-015). It lets a request through only
  with a company's key.
- Until now each key was made by hand and added to that program's settings, so each change needed a restart.
- That program never reads the site's database (ADR-015), and companies have no accounts here: whoever signs in is
  staff and sees unpublished results (ADR-006, ADR-007).

## Options

### A. A page on the site; the other program asks the site for the keys (chosen)

- **+** the sign-in, the roles and the audit log are here already
- **–** the site's database holds the list of companies

### B. A page in the other program

- **+** nothing about companies on the site
- **–** a second sign-in for admins, and a second database with its backups

### C. As before: by hand, in the settings

- **+** nothing to build
- **–** a restart for each change, and nobody sees who changed what

## Criteria × options

| Criterion | Option A | Option B | Option C |
|---|---|---|---|
| Effort: to build and to maintain | 0 a page, two tables | – a sign-in and a database too | + none |
| Safety: ending a key | + within a minute | + at once | – at the next restart |
| Traceability: who gave a key | + audit log | – to build | – none |

## Decision

We choose A, for the effort and the traceability.

- **The page** `/admin/companies` is for admins only (`company.manage`). Adding a company makes its key. A company has
  one key that works at most: replacing it ends the old one, revoking it leaves none.
- **A key is shown once**, on the page that answers its making, which no browser may keep. The database has its
  SHA-256 only, and the audit log not even that.
- **The other program asks** `/api/company-keys` for the SHA-256 of the keys that work, each with its company's name. It
  sends a secret that both have in their settings (`TRIALWATCH_COMPANY_KEYS_SECRET`). Without it, or with one shorter
  than 32 characters, the address isn't there. It is the one address that no role of the chart opens.

## Consequences

**Easier:** a company is added, or its key ended, in a browser, with a record of who did it.

**Harder:** the names of companies are in the site's database and its backups; the secret has to be the same in two
places.

## Revisit when · Lab

**Revisit when:** a company needs more than one key, a limit of its own, or to know which of its people asked.

**Lab:** `tests/test_companies.py` (who may open the page, a key shown once and never stored, replacing and revoking,
and the address with and without its secret).

# ADR-014: Visitors report incorrect data; only admins read it, and it is deleted after 12 months

**Status:** accepted · **Date:** 2026-12-28 · **Supersedes:** none · **Superseded by:** none

## Question

How do we learn that something on a trial's page is wrong, now that no person looks at a run's results?

## Context

- Runs leave nothing to a person (ADR-012), and an admin can hide a trial (ADR-013). What is missing is somebody who
  notices the mistake: a sponsor, a patient, a researcher.
- To ask back we need an email address. That is personal data, the first TrialWatch keeps of visitors.
- A public form attracts programs that fill in every form they find.

## Options

### A. An email address on the page

- **+** nothing to build
- **–** reports don't say which trial and result they mean; the data ends up in somebody's mailbox, for good

### B. A form of our own, kept in our database (chosen)

- **+** each report names the trial and the result shown; one list to work through; deletion is up to us
- **–** we must protect and delete the data ourselves

### C. A form service

- **+** spam protection included
- **–** visitors' data goes to another company, with its cookies

## Criteria × options

| Criterion | Option A | Option B | Option C |
|---|---|---|---|
| Quality: can we act on a report? | – which trial? | + trial and run known | 0 |
| Privacy | – in mailboxes | + one table, deleted on time | – another company |
| Effort: to build | + none | – form, page, deletion | 0 |

## Decision

We choose option B: a report we can act on, and data we control.

- **The form** is on every public trial page: a message, and an email address if one likes. We don't ask for a name
  or company: we don't need them to act on a report. A report changes nothing by itself: else anyone could hide any
  trial.
- **Admins only** read and close reports (`report.handle`), as fixed or not an error, with a note.
- **The personal data** is in `feedback.trial_report` only: not in addresses, logs, spans, metrics, the audit log or
  anything sent to a model. It is deleted 12 months after the report is closed, or at once on request, for every
  report sent with the same email address. What stays is the trial, the dates and how the report ended.
- **Against programs:** a small sum in words ("What is seven plus four?"), good for one try, right or wrong; a field people don't see; at
  least 3 seconds to fill in the form; length limits; 5 reports an hour from one address (kept in memory for that hour) and 60 from
  everybody. No captcha of another company, with its script and cookies. The sum stops programs that spam every form,
  not one written for this site; the limits keep that one small.
- **The visitor's address** is the one Cloudflare names, believed only when Cloudflare is who connected to our proxy
  (`web/visitor.py`): else visitors would share a limit, or write themselves a new address for each report.
- **The privacy page** names who answers for the data, and Cloudflare, through which every report passes. Without that name and address (`TRIALWATCH_PRIVACY_NAME`,
  `TRIALWATCH_PRIVACY_EMAIL`) the form is off.
- **No email to admins** in this version: the menu shows how many reports are open.

## Consequences

**Easier:** mistakes come to us, with the trial and result they are about.

**Harder:** we answer for personal data: requests to see or delete it need an answer.

## Revisit when · Lab

**Revisit when:** spam gets past the sum and the limits (then a service such as Cloudflare Turnstile), or reports wait unseen for days (then email the admins).

**Lab:** `tests/test_feedback.py` (the form, its limits, who may read, deletion, and that nothing leaks into logs or
the audit log).

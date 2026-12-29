# Decisions

Architecture decision records: one page per decision, with its options, trade-offs and when to revisit it. They
are kept in the repo only, not on the docs site. A superseded or amended ADR stays, naming what replaced it. New
ones start from the [template](ADR-template.md).

| ADR | Decision | Status |
|---|---|---|
| [ADR-001](ADR-001-success-criteria.md) | Match Bruckner's reviewers (its 99% publication line is replaced by ADR-007) | accepted |
| [ADR-002](ADR-002-workflow-or-agent.md) | Workflow or agent, per step | proposed, not written |
| [ADR-003](ADR-003-sources-and-gold-datasets.md) | Source-agnostic trials, documents and gold datasets | accepted |
| [ADR-004](ADR-004-generic-check-requirements-as-data.md) | A generic check; requirements are data | accepted |
| [ADR-005](ADR-005-data-sources-in-stages.md) | Data sources in stages: registry, list, evidence | accepted |
| [ADR-006](ADR-006-auth-and-roles.md) | Sign-in and an action → role chart (narrowed by ADR-007) | accepted |
| [ADR-007](ADR-007-public-and-staff-data.md) | What the public sees: every judgement published; staff only withdraw (amended by ADR-008, ADR-011 and ADR-013) | accepted |
| [ADR-008](ADR-008-patient-search.md) | Patient search over trials that recruit now | accepted |
| [ADR-009](ADR-009-model-calls-in-batches.md) | Model calls in Message Batches, at half price | accepted |
| [ADR-010](ADR-010-one-refresh-for-every-trial.md) | One refresh for every trial; checks follow the code (amends ADR-009's refresh) | accepted |
| [ADR-011](ADR-011-one-check-the-24-items.md) | One check, the 24 items of Annex IV; the reviewers' three questions are read from its answers | accepted |
| [ADR-012](ADR-012-no-person-in-a-run.md) | No person in a run: a trial that can't be read counts as not reported | accepted |
| [ADR-013](ADR-013-pending-trials.md) | An admin can hide a trial while it is looked into (amends ADR-007) | accepted |
| [ADR-014](ADR-014-reports-from-visitors.md) | Visitors report incorrect data; only admins read it, and it is deleted after 12 months | accepted |
| [ADR-015](ADR-015-data-addresses.md) | Two read-only addresses give programs the search and a published result as JSON | accepted |
| [ADR-016](ADR-016-companies-and-keys.md) | Admins manage companies and their access keys on the site | accepted |

The [AI decision map](ai-decision-map.md) lists the 21 decisions every production AI system has to make, each
tied to a TrialWatch case and a lab; the [roadmap](roadmap.md) of 2026-11-01 orders them into ADR sessions.

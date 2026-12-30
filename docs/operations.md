# Operations

How TrialWatch runs: the image, the Docker Compose stack, the web interface, jobs, spend, Grafana, backups, the
database, tests and CI.

```mermaid
flowchart TB
    you["Your machine<br>terminal: uv run trialwatch … · browser: 127.0.0.1:8010<br>psql · uv run pytest (its own &lt;db&gt;_test)"]
    people["People on the internet<br>https://TRIALWATCH_DOMAIN"]
    admins["Admins<br>/grafana/ (signed in through /auth/grafana)"]
    actions["GitHub Actions: image.yml (each merge to main)<br>tests → build → push"]
    ghcr[("ghcr.io/shmarlya/trialwatch (+ -migrate, -proxy, -grafana, -dbtools)<br>:latest · :sha-&lt;commit&gt;")]
    subgraph compose["Docker Compose (compose.yaml)"]
        subgraph server["profile server"]
            caddy["caddy<br>HTTPS, no access log"]
            web["web<br>trialwatch web --no-worker<br>/healthz · /readyz"]
            lgtm["lgtm<br>Grafana · Prometheus · Tempo · Loki"]
            grafana_role["grafana-role<br>sets grafana_ro's password, exits"]
            backup["backup<br>daily pg_dump → data/backups"]
        end
        worker["worker<br>queued jobs, retries, schedules"]
        migrate["migrate<br>dbmate: db/migrations/*.sql"]
    end
    db[("db: postgres:18-alpine<br>127.0.0.1:5432 only")]
    external["CTIS public API · Claude API<br>GeoNames · MeSH (once per load)"]
    actions --> ghcr
    ghcr -. "docker compose pull" .-> web
    ghcr -. "docker compose pull" .-> worker
    people --> caddy --> web
    admins --> caddy
    caddy -- "/grafana/" --> lgtm
    you -.-> db
    web --> db
    worker --> db
    migrate --> db
    backup --> db
    grafana_role --> db
    lgtm -- "report.* views, as grafana_ro" --> db
    web -- "OTLP" --> lgtm
    worker -- "OTLP" --> lgtm
    worker --> external
```

## Running it

Copy `.env.example` to `.env` and set a password first. Every `trialwatch` command reads `.env`, so
`uv run trialwatch …` on this machine uses the same database as the containers. This starts the database and
applies the migrations:

```bash
docker compose run --rm migrate
```

`docker compose up -d` runs three services: `db` holds the data and is reachable from this machine only
(`127.0.0.1:5432`, volume `pgdata`, TimeZone UTC); `migrate` applies `db/migrations/*.sql` with dbmate and writes
`db/schema.sql`, then exits (the others start only if it succeeds; dbmate 2.37, `./db` mounted); `worker` runs
`trialwatch worker`. On this machine you run the site itself with `uv run trialwatch web` (below).

On a server, `docker compose --profile server up -d` also runs the site, Grafana and the backups:

- `web` runs `trialwatch web --host 0.0.0.0 --no-worker` in the image `ghcr.io/shmarlya/trialwatch` (Python 3.13,
  non-root, `ENTRYPOINT trialwatch`), with `data/` mounted read-only. Only
  `caddy` reaches it, so it trusts caddy's `X-Forwarded-*` headers (`FORWARDED_ALLOW_IPS`). Docker checks it with
  `/healthz` (the server is up; it asks nothing of the database); `/readyz` says whether the database answers and
  at which migration (503 when it doesn't).
- `caddy` serves HTTPS at `TRIALWATCH_DOMAIN` (in `.env`; a Let's Encrypt certificate, renewed by itself, kept in
  the volume `caddy-data`) and sends everything to `web` (`ops/caddy/Caddyfile`), `/grafana/` to `lgtm`. It keeps
  no access log: a search's address can be about someone's health, and `web` logs each request without its query
  string or the visitor's address.
- `lgtm` (`grafana/otel-lgtm`, pinned) is Grafana with Prometheus, Tempo and Loki, for admins
  ([below](#grafana)). No port of it is published.
- `grafana-role` gives `grafana_ro`, the database role Grafana reads with, its password, then exits.
- `backup` dumps the database every day ([below](#backups)).

To deploy: point the domain's DNS at the machine; copy `.env.example` to `.env` and set the passwords,
`TRIALWATCH_DOMAIN`, `TRIALWATCH_ADMIN_EMAIL`/`_PASSWORD` (the first admin), `OTEL_EXPORTER_OTLP_ENDPOINT=http://lgtm:4318`
and `GRAFANA_DB_PASSWORD`; then `docker compose pull && docker compose --profile server up -d`. The worker loads
the reference data by itself when it starts (a job of kind `reference`, below); switch the refresh's schedule on at
`/admin/jobs`, and set a spending cap at `/admin/spend`.

To update: merge into `main`. The **Image** workflow runs on each push to `main` (not when only the docs site
changed; by hand: Actions → Image → Run workflow, or `gh workflow run image.yml --ref main`). It runs the
tests, then pushes `ghcr.io/shmarlya/trialwatch` tagged `sha-<commit>` and `latest`. On the server: `git pull` (for compose and `db/migrations`), then
`docker compose pull && docker compose --profile server up -d` (migrations run first). To roll back, set
`TRIALWATCH_TAG=sha-<commit>` in `.env` and run the same two commands. `up -d --build` builds from the checkout
instead.

One-off commands run in the same image: `docker compose run --rm web source list`.

**OCR for files read before it**: transfers OCR each file they read, and every refresh looks at every file stored
before that OCR has not looked at for everything it looks for now (pictures, garbled text layers, images on text
pages: `ocr.LOOKS_FOR`), for its pages not looked at yet (its `ocr` step, before the checks, however long it takes:
about a second per page read, `TRIALWATCH_PDF_READERS` files at once). The release that added garbled layers and
images on text pages has every file of up to 1,000 pages looked at once more by the next refresh: hours. To do it sooner, by hand: `docker compose run --rm worker
source ocr --all` (on Coolify, in the worker's terminal: `trialwatch source ocr --all`). A file whose OCR fails is
listed on the refresh's page with the reason in `core.file.ocr_error`, and in the currency report.

**A release** (any change to the code, the prompts, the requirement sets or the setups) is reached by the next
refresh, for every trial (ADR-010). What changes how answers are read or judged (the count parser, quote
verification, the rules) costs nothing: the recorded answers are judged again. What changes what the model is asked
(the prompt, retrieval, page text) asks every affected trial again once (about $0.015 a trial with Haiku, half in
batches), within the monthly cap.

## Coolify

[compose.coolify.yaml](https://github.com/shmarlya/trialwatch/blob/main/compose.coolify.yaml) is a smaller stack
for a host that has nothing of the repository, such as Coolify: the database, `web` and `worker`, nothing else.
Coolify does the rest: its proxy holds the certificate and sends plain HTTP to `web` on port 8010, it shows each
container's memory and CPU, and it backs the database up. `web` and `worker` run the app's image, which carries
the migrations and dbmate: each runs `dbmate --wait up` before it starts (a lock makes the second wait, then find
nothing to do). Every service has a memory and CPU limit (web 512 MB and one CPU, worker 2 GB and two CPUs, db
768 MB and one CPU; the worker reads PDFs in short-lived child processes, two at once while their estimated
memory fits in 1,400 MB of its 2 GB (`TRIALWATCH_PDF_READERS`, `TRIALWATCH_PDF_MEMORY_MB`, set in Coolify's
Environment Variables), see [page text](sources-and-gold.md)),
so the stack needs about 3.3 GB and at least two CPUs beside Coolify's own (on one CPU, Docker refuses the
worker's `cpus: 2.0`: set it to 1.0 and `TRIALWATCH_PDF_READERS` to 1). No Grafana here (compose.yaml has it, for a server of our own): admins watch it at [Health](#health), and the worker emails alerts.

1. Have an image: the **Image** workflow pushes one on each merge into `main` (or run it by hand on `main`).
2. In Coolify: **New resource → Docker Compose Empty**, and paste `compose.coolify.yaml`.
3. **Environment variables** (Coolify lists the ones the file uses):
   - required: `TRIALWATCH_DOMAIN` (e.g. `trialwatch.app`), `POSTGRES_PASSWORD`;
   - for sign-in: `TRIALWATCH_ADMIN_EMAIL`, `TRIALWATCH_ADMIN_PASSWORD` (the first admin, 12+ characters);
   - for reports of incorrect data: `TRIALWATCH_PRIVACY_NAME`, `TRIALWATCH_PRIVACY_EMAIL` (who answers for visitors'
     personal data, shown publicly on `/privacy`; without both, the form and the page are off). The pages for
     companies (`/companies`) show the same address and ask companies to write to it;
   - for companies' access keys, made on `/admin/companies` (ADR-016): `TRIALWATCH_COMPANY_KEYS_SECRET`, a random text of
     32 characters or more (`openssl rand -hex 32`), the same as in the settings of the companies' server; without it
     that server gets no keys;
   - for checks and AI tags: `ANTHROPIC_API_KEY`;
   - optional: `TRIALWATCH_TAG` (default `latest`; `sha-<commit>` pins one), `POSTGRES_USER` and `POSTGRES_DB`
     (both `trialwatch`).
4. Give the **web** service the domain with its port, `https://trialwatch.app:8010` (the port tells Coolify's
   proxy where `web` listens; visitors still use plain `https://trialwatch.app`). Leave `worker` and `db` without
   one. DNS: an `A` record for the domain to the server.
5. Deploy.
6. Backups: the **db** service's **Backups** tab, a daily schedule to an S3 destination (Coolify's
   **S3 Storages**), so the copies leave the server.
7. Once: `CREATE EXTENSION pg_stat_statements;` in the database (Coolify's terminal on `db`:
   `psql -U trialwatch trialwatch`), so `pg_stat_statements` shows which statements take the time (the `db`
   service loads the library; its settings are sized for its 768 MB).

To update: merge into `main`; the Image workflow pushes the new `latest`. Then **Redeploy** in Coolify (it pulls
`latest`) when you want it live. To roll back, set
`TRIALWATCH_TAG=sha-<commit>` and redeploy (a migration is not undone: roll back only to an image whose migrations
the database already has). One-off commands: Coolify's terminal on the `web` container, e.g. `trialwatch geo load`.
A database deployed before step 7 was in this list needs it once too, after the redeploy that restarts `db` with
its new settings: until then the "A page is slow" query below finds no `pg_stat_statements`.

## Web interface

```bash
uv run trialwatch web --reload
```

It opens on http://127.0.0.1:8010 and reads the database and `ANTHROPIC_API_KEY` from `.env`. On the Sources page,
sync a registered source's list, then transfer the evidence of the trials you tick or of all pending, failed or
stale ones, or add a trial by hand with uploaded PDFs; then run the evidence check. Each runs as a background job
with live progress. Staff browse every trial with its identifiers, documents and history (who added what, when),
each check's judgement with its step-by-step trace, and every run with its prompt and settings. The Gold page
searches the gold datasets ([sources and gold](sources-and-gold.md#gold-datasets)).

The site answers only requests addressed to this machine (127.0.0.1, localhost, ::1; `TRIALWATCH_HOSTS` adds other
names) and takes form posts only from its own pages. A stored PDF opens in the browser's viewer, sandboxed; any
other file is downloaded; uploads must be PDFs. Served on a network, it needs HTTPS in front (compose's `caddy`): off
this machine the session cookie is sent over HTTPS only.

Programs get JSON at two public, read-only addresses ([ADR-015](adr/ADR-015-data-addresses.md)):
`/api/recruiting?what=diabetes&where=Paris` (the search of `/find`, with its parameters) and
`/api/results/2023-500097-11-00` (a trial's published result, item by item).

The web server takes its database connections from a pool (`src/trialwatch/db/__init__.py`, opened when the server
starts); a connection goes back with its session reset, so a request never writes as the one before it or holds
its locks. The worker and the command line open a connection of their own each time.

### Sign-in and roles

Anyone not signed in sees the home page, the checked trials, the reports by country and sponsor and the FAQ, the sign-in page, the published judgements with their trace
([checks](checks.md#publication)) and the pages of trials that recruit now ([search](search.md)). Everything else
needs a signed-in admin or moderator ([ADR-006](adr/ADR-006-auth-and-roles.md)). What each role may do is one chart,
`src/trialwatch/auth/actions.py`, shown at `/admin/roles`: moderators add trials, upload documents, edit sponsors,
transfer evidence, run dry-run checks, withdraw a judgement with a reason and stop their own jobs; only admins sync
and configure sources, run checks that call the model, stop other people's jobs, change schedules and the spending
cap, and manage users (`/admin/users`). The same rules hold for scripts calling the routes (401 when not signed in,
403 when the role may not), and writes are recorded as the signed-in person.

A browser gets an HTML page for an error (403, 404, 500); scripts get the plain or JSON answer. An error nobody
handled is logged by `trialwatch.web` with a short reference, and its page shows the same reference, so a person
reporting it can be matched to the log line.

People sign in with their email and a password (at least 12 characters). There is no sign-up. A session is a
random token in the HttpOnly, SameSite=Lax cookie `tw_session`, stored only as its SHA-256; it ends after 12 hours
unused, after 7 days, at sign-out, and when the user's role or password changes or they are disabled. The first
admin comes from `.env`: set `TRIALWATCH_ADMIN_EMAIL` and `TRIALWATCH_ADMIN_PASSWORD`, and `trialwatch web` adds
that admin when it starts, if no user has that email yet. It never changes an existing user, so changing the
password in `.env` later does nothing. Or add one from the terminal (it asks for the password):

```bash
uv run trialwatch user add you@example.org --role admin
```

`user list`, `user role EMAIL ROLE`, `user password EMAIL` and `user disable EMAIL` (`--enable` to undo) manage
them; the command line itself is not limited by roles, since it holds the database password.

## Jobs, the worker and the refresh

A form on the site does not run its step itself: it queues a job (`jobs.job`), and the worker runs the queued jobs
one at a time, each as whoever created it. `trialwatch web` starts a worker of its own as a child process, writing
to the same terminal, and stops it when the server stops (it doesn't restart with `--reload`: restart the server
to run changed job code). Where a worker runs separately (compose's `worker` service, another machine), start the
site with `--no-worker`, or leave it: several workers are safe, each takes a different job. A worker on its own:

```bash
uv run trialwatch worker
```

**Reference data.** Patient search reads GeoNames (places, countries, where each site is) and MeSH (what a
condition's name means), which no source gives. Without them the site still runs, but a search reads "Paris" and
"France" as words in the trials' texts, not as where they recruit (production went without both in 2026-11:
"Paris" found 1 of the 991 trials recruiting near it). So when the worker starts and either is missing, it queues
a job of kind `reference` (`jobs/reference.py`, ahead of TrialWatch's other jobs) that downloads and loads what is
missing: GeoNames and then every site's point (`geo load`), MeSH and then every search document (`vocab load`). A
download that fails is tried again later, like any job; a worker started again later queues another, and so does
a load whose sites or search documents were left half done (a worker stopped mid-way): the job carries on with them. Until it has
run, the web server says so in its log at start, staff see a warning on every page, and the search page tells the
public that searching by place is not available. To load a newer release, run `geo load` or `vocab load` by hand.

Every kind of job (sync, transfer, check, annotate, refresh, reference) is one entry in `src/trialwatch/jobs/tasks.py`: its
label, how many attempts it gets, whether the spending cap holds it, how its params are checked when it is queued,
and the step that runs it. The commands `source sync`, `source transfer`, `search annotate` and `check evidence`
run the same steps here and now, without the queue. Jobs survive restarts. Every kind gets 2 attempts: a failed
attempt is tried again after about a minute; a retry redoes only what is left (the keys not transferred yet, the trials whose model call
failed for a passing reason such as an overload). An error that a retry can't fix (an unknown source, an invalid
setup, a bad API key) fails the job at once.

**Waiting on a batch.** A check or tagging job whose setup sends its calls in Message Batches
([ADR-009](adr/ADR-009-model-calls-in-batches.md)) does not keep the worker while Anthropic answers: after sending a
batch it is **waiting** (not an attempt; its page says which batch, how many requests are answered so far, and when
it is asked about next). Every minute the worker's housekeeping asks Anthropic about the batches that are due (every 2
minutes for the first half hour, then every 10) and queues each job whose batch has ended; it goes on from the
answers and may send another batch (widening, the second try, the next part of a study report), or finish. A batch not ended 25 hours after it was
sent is cancelled at Anthropic (its unanswered requests come back canceled, and are sent again). A job whose batch can't be found with
the API key fails at once; one that can't be reached for two days fails. Cancelling a waiting job cancels its batch
at Anthropic; cancelling one queued or held between rounds lets it run once more: either way the answers it got are
recorded (they are billed) and the job ends cancelled. TrialWatch's own batched job that reaches the cap stops (it is not held): its run ends and what it
judged is published. The refresh does not run batched checks or tags itself: it queues a check job and a tagging
job (automatic); one still open from an earlier refresh fails the refresh's step, loudly.

How a job ends: **succeeded**, everything done, with a note when files or trials could not be read (ADR-012); **partial**, it ran to its end but some items did not succeed (a
trial whose transfer still failed on the last attempt, or a check call that failed); **failed**, it could not run as a whole (a crash, the database or the network
gone, a source whose list could not be read, a refresh step that broke, an error a retry can't fix); or
**cancelled**. A partial or failed job's page lists what did not succeed, each with a button to do it again;
partial jobs are listed under Ended, not in the staff banner (what they left is often for good: a file the source
publishes broken). A job whose worker died (no heartbeat for 5 minutes) goes back to the
queue. Jobs can be cancelled; a running one stops after the trial or page it is on, and what it did so far is kept.
A long transfer says every 50 trials how long a trial takes and about how long is left. A job's page shows how
far it is (trials done of trials to do, a percentage, how long it has run and about how long is left; transfers,
checks and tagging count their trials, written with the heartbeat), its lines 200 at a time (the latest page
follows a running job; "only what went wrong" keeps the lines about failures), and after an attempt what failed,
trial by trial: each with its page (Inspect) and a button that does it again (a transfer of that trial, every
document downloaded again, or a check with the same setup), and for a transfer one that redoes them all.
`/admin/jobs` lists them by status, with the failed and held ones first (every staff page shows a banner while
there are any), their errors and their progress per attempt; an admin can try one again.

**Schedules** (`jobs.schedule`) start switched off: an admin starts or stops one and sets how often it runs (daily,
weekly or monthly, at an hour UTC) under Schedules on `/admin/jobs`; stopping one leaves a job it already started
running. The first is `weekly-refresh`, every Monday at 03:00 UTC by default (daily keeps the search's
"recruiting" fresher). It starts the **refresh** (ADR-010): one workflow for every trial, whatever happened to it before. Step after step it
syncs every switched-on source's list, transfers every trial a source lists (its record fetched again; a document
downloaded when its version is new or missing), OCRs every file not looked at yet, tags with AI every recruiting
trial, then checks every trial ready for a check with the default setup and today's code (`src/trialwatch/jobs/refresh.py`).
The check runs only while an admin has set a monthly cap at `/admin/spend`: without one the refresh's page says it
was skipped. A change of the questions, the prompt, the model or how pages are read asks about every trial again
(about $20 for all of them, December 2026); otherwise only new and changed trials cost anything. Of a trial's study
reports it reads up to 600 pages, in 5 to 10 parts, each a batch of its own, so a run that reads new study reports
takes some rounds more.
A request the model was already asked, exactly, is answered from its recorded call, so an unchanged trial costs
nothing; a judgement that comes out the same is confirmed (`checks.confirmation`), a different one is saved and
published. Nothing is left out for an earlier result: no "stuck" trials, no failures waiting for a person, no "nothing
changed". The last of its jobs to end writes the **currency report** (its result's `currency` and its lines): every
trial not current with its source, its documents or today's code, step by step (transfer, OCR, check, tags), with
why (`src/trialwatch/jobs/currency.py`). A step that fails doesn't stop the others: a step that broke as a whole
fails the refresh, items that failed inside a step make it partial; either way the next attempt carries on from
what is stored (a source synced in an earlier attempt isn't listed again; a trial transferred since the refresh
began isn't transferred again). The spending cap stops the refresh, or its check or tagging job, when it is
reached: nothing waits for the cap, and what it did not reach is in the next report. While it runs, a job a person queues waits for it, unless a second worker
runs. Everything it does, and what TrialWatch publishes by itself, is recorded as the actor `trialwatch`
(`core.actor` 1), not as a person.

| Where | What |
|---|---|
| `web/app.py`, `web/deps.py`, `web/visitor.py`, `web/home.py` | the app (hosts, form origins, error pages, health) and what every route shares (templates, sign-in, the action guard, `with_error`, the visitor's address behind Cloudflare); the public's home page, checked trials (`/checked`) and FAQ (`/faq`); staff's home page, the workflow |
| `<part>/routes.py` | each part's pages and forms: `trials/`, `checks/`, `search/`, `gold/`, `sources/`, `jobs/` (queuing jobs, their live progress, schedules, spend), `auth/` (sign-in, users, the chart) |
| `web/templates/`, `web/static/` | pages, and the brand and UI components ([STYLE.md](../STYLE.md), UI) |
| `auth/` | accounts, passwords, sessions, the action chart |
| `jobs/tasks.py`, `worker.py`, `steps.py`, `refresh.py`, `retry.py` | every kind of job, the worker, what each kind does, the refresh, retries |
| `config.py` | every setting read from the environment (and `.env`) |
| `llm.py`, `prices.json` | every model call: the client, pricing per billed attempt (at batch prices for Message Batches), recording it as spend; sending batches and reading their answers |
| `batching.py` | a run's rounds of Message Batches, shared by checks and tagging (ADR-009) |
| `telemetry.py` | what TrialWatch records about itself for admins: traces, metrics, JSON logs, redaction ([below](#what-trialwatch-records-about-itself)) |
| `db/__init__.py` | connections: the web server's pool, everyone else's own |
| `db/overview.py`, `db/auth.py`, `db/jobs.py`, `db/costs.py`, `db/health.py` | their SQL |

## What TrialWatch records about itself

For admins, through OpenTelemetry (`src/trialwatch/telemetry.py`), in two places:

- **Its own database, always** (`trialwatch web` and `trialwatch worker`): every minute each process writes what its
  counters and histograms counted in that minute (`core.metric_point`) and the warnings and errors it logged
  (`core.log_event`). [Health](#health) reads them. This needs no other service, so it is how a Coolify server is
  watched.
- **Grafana, when `OTEL_EXPORTER_OTLP_ENDPOINT` is set** (compose.yaml's `lgtm`, OTLP over HTTP): traces, metrics and
  every log line ([Grafana](#grafana)).

Without either (the tests, the command line) recording costs next to nothing. Either way their logs are JSON lines on
stderr (time, level, logger, message, and the trace they were written in), which Coolify shows as the service's Logs.

- **Traces**: every request (not `/healthz`, `/readyz`), with its database queries (SQL without parameters) and
  outgoing HTTP calls; and the work: `jobs.run` (one job attempt; the job's page shows its trace id), `ingest.trial`
  (one trial transferred), `checks.trial` (one trial checked), `llm.call` (one model call), `search.find` (one
  search: counts only). An unhandled error's page shows its trace id as the reference to search for.
- **Metrics**: `trialwatch.llm.calls`, `.tokens`, `.cost`, `.duration` (by model, operation, outcome);
  `trialwatch.search.requests`, `.duration` (by outcome: hits, empty, error); `trialwatch.source.fetches` (by
  source, outcome: ok, not_found, error); `trialwatch.jobs.finished`, `.duration` (by kind, status); and
  `trialwatch.worker.heartbeat` (when the worker last said it is alive); `trialwatch.http.duration` (each request
  the web server answered, by route pattern such as `/trials/{trial_id}`, method and status class; not `/healthz`,
  `/readyz`). Durations have buckets in seconds (5 ms to 2 h). The queue, spend and judgements are read from
  Postgres, not counted twice.
- **Privacy** (ADR-008): what someone searched for is recorded nowhere. Every span is redacted before it leaves the
  process: no query string (`url.query`, `url.full`, `http.target`, `http.url`) and no visitor's address
  (`net.peer.ip`, `client.address`, …), and on `/find` an error keeps its type only, not its message or traceback;
  access log lines leave out query strings and the visitor's address; libraries that log whole
  addresses (`httpx`, `httpx2`) log warnings only. `tests/test_telemetry.py` searches with a marker word and checks
  it appears in no span, event, metric or log.
  Reports of incorrect data (ADR-014) hold a visitor's email address and message: they are in
  `feedback.trial_report` only, never in an address, a log line, a span, a metric or the audit log, and an error on
  `/trials/<id>/report` or `/admin/reports` keeps its type only. The worker deletes them 12 months after the report
  was closed. Backups made before then still hold them until they are deleted themselves.
- **The worker's heartbeat**: it touches `TRIALWATCH_HEARTBEAT_FILE` (default `/tmp/trialwatch-worker.alive`) every
  loop and every 30 seconds while a job runs; compose's healthcheck reads its age. A job that has not moved (no
  progress line, document, file read or download chunk) for `TRIALWATCH_STUCK_MINUTES` (45) is not kept alive by
  it: the worker logs "has not moved for … (last: …)" and exits, the container's restart policy starts a new one,
  and the job, queued again 5 minutes later, resumes where it was. Outside a container (`trialwatch web` with its
  own worker) nothing restarts it: start it again.
- **The database going away**: connections give up connecting after 10 s and notice a database that vanished
  within about 90 s (TCP keepalives); a job's statements stop after 15 minutes. The worker connects again with a
  growing pause; the job in hand fails its attempt and is tried again later, the trial it was on left failed.

## Health

Admins open **Health** in the menu (`/admin/health`, action `ops.view`). It reads only TrialWatch's own database, so it
works on Coolify, where there is no Grafana (it took the server down: Grafana, Prometheus, Tempo and Loki in one
container, with no memory limit).

- **Checks**, asked on each visit (`src/trialwatch/health.py`): the worker is alive (it wrote its heartbeat in the
  last 5 minutes); no job failed or is held; no queued job has waited over an hour; spend is under 80% of the cap;
  under 1% of requests failed with a server error in the last 10 minutes; no error was logged in the last hour; every
  source with a list was synced in the last 8 days.
- **Over the last hour, day, week or 30 days**: requests by route (count, server errors, mean, 95th percentile: at
  most the bound of the bucket it falls in), patient searches by outcome, job attempts by kind, model calls and their
  cost, records fetched from sources.
- **Warnings and errors**, newest first, with their traceback. An error page's reference is in its log line's
  message. Every other line (info, the access log) is in the container's log only.
- **Kept**: metric points 90 days, warnings and errors 30 (the worker forgets older ones daily).

### Alerts by email

Every 5 minutes the worker asks the same checks (`src/trialwatch/alerts.py`). Each one that turns bad is logged as a
warning and, when email is set up, emailed once; it is emailed again only after it was good in between, and "no job
needs attention" each time more jobs fail or are held. The worker's own check is not emailed: a stopped worker sends
nothing. Coolify's notifications (**Notifications** → Email, Discord, Telegram …; "container status changes") say
when a container stops or restarts, and `/admin/health` says when the worker was last heard from.

Set in Coolify's Environment Variables (or `.env`), for the worker:

| Variable | What |
| --- | --- |
| `TRIALWATCH_ALERT_EMAIL` | who gets the alerts, comma-separated |
| `TRIALWATCH_SMTP_URL` | the mail server: `smtps://user:password@host:465` (TLS) or `smtp://user:password@host:587` (STARTTLS); a `@` in the user name is `%40` |
| `TRIALWATCH_ALERT_FROM` | the sender (default: the user name) |
| `TRIALWATCH_HOSTS` | the site's name, for the links in the email (the web service has it already) |

Without the first two nothing is sent; the page and the log still say it.

## Grafana

Admins open `https://TRIALWATCH_DOMAIN/grafana/`, signed in through TrialWatch: before each request caddy asks
`web` who is signed in (`/auth/grafana`: an admin's email in `X-WEBAUTH-USER`; someone not signed in goes to the
sign-in page first; anyone else is refused), and Grafana believes that header and nothing else (auth proxy; its own
login form and anonymous access are off; caddy drops the header from a browser). Only admins have the action
`ops.view`; moderators see `/admin/jobs` and `/admin/spend` but not Grafana.

### Opening it

Grafana runs only in the server setup; `uv run trialwatch web` alone has none.

1. In `.env`: `OTEL_EXPORTER_OTLP_ENDPOINT=http://lgtm:4318` and a `GRAFANA_DB_PASSWORD`. On your own machine
   leave `TRIALWATCH_DOMAIN` empty: caddy then serves `https://localhost` with a certificate of its own (the
   browser warns once).
2. `docker compose --profile server up -d`.
3. Sign in to TrialWatch as an admin (`https://<domain>/login`), then click **Grafana** in the menu, or open
   `https://<domain>/grafana/`. Dashboards → folder **TrialWatch**.

Only the `web` and `worker` containers send telemetry there: a `uv run trialwatch web` on the host does not reach
`lgtm` (no port of it is published).

### What to watch

Once a day, or when an alert fires.

| Dashboard | Look at | Worry when |
|---|---|---|
| **Jobs** | Worker's last heartbeat; Failed, partial, held, or queued over an hour | heartbeat over 5 minutes; any row in the table (retry or cancel it on `/admin/jobs`) |
| **Spend** | This month; Of the monthly cap; Costliest check runs | the cap above 80% (at 100% automatic checks and tags stop); one run costing far more than the others |
| **HTTP** | Requests by status; 95th percentile latency by route; Warnings and errors | any 5xx (over 1% for 10 minutes alerts); a route over about 1 s; new error lines (each opens its trace) |
| **Checks** | Judgements per day by label; Model calls by outcome | model calls failing; no judgements after a refresh |
| **Sources** | Sources (last sync, last transfer, failed transfers); Records fetched by outcome | last sync older than the schedule (a week); failed transfers or fetch errors growing (CTIS changed or is down) |
| **Search** | Searches by outcome; Found nothing, last 24 hours; duration | errors; the share finding nothing rising; 95th percentile over about 1 s |

To follow one slow page or failed job: **Explore** → Tempo, search by trace id (a job's page links its own; an
error page shows its id), or Loki for its log lines.

### What is there

- **Dashboards** (folder TrialWatch, `ops/grafana/dashboards/`, changed only there): HTTP (requests, server
  errors, latency by route, warning and error logs), Jobs (heartbeat, queue, attempts, durations, what waits for a
  person), Spend (this month and the cap, per day by model and operation, the costliest runs), Checks (judgements by
  label, model calls), Sources (freshness, fetches, runs), Search (searches by outcome, empty
  share, duration). Explore searches traces (Tempo) and logs (Loki); a job's page links its trace.
- **Alerts** (`ops/grafana/provisioning/alerting/trialwatch.yaml`): the worker stopped (no heartbeat for 5
  minutes), a job failed or is held, a job waits over an hour, spend at 80% of the cap, more than 1% server errors
  over 10 minutes, the web server sends nothing, the database does not answer, no backup in 26 hours. They show in
  Grafana's Alerting page; to be told, give Grafana a contact point (`GF_SMTP_*` settings in compose, or one added
  there).
- **Postgres** is read through the `report` schema's views only (queue, spend, checks, sources, backups), by
  `grafana_ro`, which can read nothing else: no person's name or email, no session, no model request or answer, no
  document. Latency, errors and searches come from the metrics.
- **Kept**: metrics 90 days, logs 30, traces 7 (`ops/lgtm/`, volume `lgtm-data`); jobs' progress lines 90 days after
  they end, and ended sign-in sessions not at all (the worker, daily). Business data is kept.

## Backups

`backup` runs `pg_dump -Fc` into `./data/backups/` when it starts and then every day, keeps 14 days
(`BACKUP_KEEP_DAYS`), and records each in `core.backup` (an alert fires when the newest is 26 hours old). Copy
`./data/backups/` off the machine from the host, e.g. with `restic` or `rclone` in a nightly cron. To restore
one: stop `web`, `worker` and `backup`, then
`docker compose exec -T db pg_restore -U <user> -d <database> --clean --if-exists < data/backups/<file>.dump`,
and start them again.

## Spend

Every model call is one row in `core.llm_call`, kept once: the request as sent and the answer (a check's trace
and an AI tagging name it), and each billed attempt with its tokens and its cost in US dollars, priced at
Anthropic's list prices in `src/trialwatch/prices.json` (each attempt keeps the prices it was charged at; a model
missing from the list is shown as unpriced, never as $0; a new model needs a price before it runs). A call answered
in a Message Batch is priced at `batch_discount` (half) of each list price, and says so (`tier` batch, its batch and
its id in it); `/admin/spend` shows what batches cost this month and about what they saved. Runs,
judgements, trace steps and jobs show their cost to staff, and `/admin/spend` shows the totals: this month, the
last 30 days, all time, by month, model, operation and actor, and the costliest runs. An admin sets a monthly cap
there (`core.app_setting`): once this month's spend reaches it, or before a batch whose estimated cost would pass it, the refresh and its checks and tags stop (they are not held: the next refresh does what they did not reach, ADR-010); checks a person starts always
run. A round of checks sends only as many requests as the cap has room for, by their estimated cost, and the others
once those are answered and their real cost is known; answers already paid for are used again by the next refresh. The gold evaluation reports show the cost too.

## Database

Postgres 18 in Docker Compose. The migrations in `db/migrations/` are applied in order, and `db/schema.sql` is the
schema they make (generated; the migrations are the source of truth, and `db/schema.sql` lists every column). All times are `timestamptz`; the database and
every app session use TimeZone UTC. All SQL lives in `src/trialwatch/db/` (psycopg 3) (`tests/test_sql_lives_in_db.py` fails
if SQL appears anywhere else): `connect()` opens a connection in UTC and names who is writing; one module per
schema, and `db/overview.py` for the web interface's read-only pages.

Everything up to 2026-11-23 is one migration, `db/migrations/20261121120000_init.sql`, organised by schema. It
keeps the version the first squash had, and the schema it makes is the one the sixteen earlier migrations made
(checked by dumping a database built each way), so a database made with those keeps its data: delete the later
versions from `public.schema_migrations` and nothing else (`DELETE FROM public.schema_migrations WHERE version >
'20261121120000'`). New changes get new files; they are folded into the init again before the first deploy.

The tables are described with each part: [sources and gold](sources-and-gold.md#central-model-tables) (`core`),
[checks](checks.md#tables) (`checks`), [search](search.md#tables) (`search`, `geo`, `vocab`). Sign-in, jobs and
spend:

```mermaid
erDiagram
    direction LR
    actor["core.actor"]
    app_user["auth.app_user"]
    session["auth.session"]
    job["jobs.job"]
    job_line["jobs.job_line"]
    schedule["jobs.schedule"]
    llm_call["core.llm_call"]
    actor ||--o| app_user : "writes as"
    app_user ||--o{ session : "signed in"
    actor ||--o{ job : "created"
    job ||--o{ job_line : "progress"
    schedule |o--o{ job : "started"
    job |o--o{ llm_call : "model calls"
    actor ||--o{ llm_call : "for"
```

| Table | What it holds |
|---|---|
| `auth.app_user` | a person who can sign in: email (unique, lower case), argon2id password hash (left out of the audit log), role (admin, moderator), their `core.actor`, disabled_at |
| `auth.session` | a signed-in browser: the SHA-256 of the cookie's token (the token isn't kept), user, last seen, expiry |
| `jobs.job` | one job: kind (sync, transfer, check, annotate, refresh), params, automatic (the cap applies), schedule, priority, status (queued, running, waiting on a Message Batch, held, succeeded, partial, failed, cancelled), the batch it waits on and when it is asked about next, attempts and retries, the worker on it and its heartbeat |
| `jobs.job_line` | a job's progress lines, per attempt |
| `jobs.schedule` | when a job starts by itself: name, kind and params, frequency (daily, weekly, monthly), weekday, hour UTC, enabled, next run |
| `core.llm_call` | every model call, one row each, failed ones too: model asked and model that answered, operation (check, annotate), run, trial, call number, job, the request as sent (no system prompt; files by sha256), the answer, stop reason, latency, error, the provider's request id, and each billed attempt priced (more than one after a fallback, or a refusal in a batch asked again directly) with their sums: tokens, cost, attempts on an unpriced model; tier (direct or batch), its batch and its custom id there |
| `core.llm_batch`, `core.llm_batch_item` | each Message Batch a run sent (ADR-009): Anthropic's id, operation, job, run, round, status, estimated cost, Anthropic's counts, when sent, ended and collected; and its requests: custom id (the sha256 of the request), trial, call number, model, and the call it was recorded as |
| `feedback.trial_report` | what visitors reported as incorrect (ADR-014): trial, run shown, email, message, status, who closed it and when, `erased_at`; the audit log has none of the personal columns |
| `companies.company`, `companies.access_key` | companies with access keys (ADR-016): name, who added it; each key it got as its SHA-256 (left out of the audit log), who made and who ended it; one key per company works at most |
| `core.app_setting` | settings an admin changes (audited): `spend.monthly_cap_usd` |
| `core.backup` | each nightly backup: file, size in bytes, when ([backups](#backups)) |
| `core.metric_point`, `core.log_event` | what the web server and the worker record about themselves each minute: counters, histograms and gauges (kept 90 days), warnings and errors (30 days), for [Health](#health) |
| `report.*` | views Grafana reads as `grafana_ro`: jobs, llm_calls, spend, spend_cap, check_runs, judgements, ingest_runs, sources, backups |
| `public.schema_migrations` | dbmate's own table: which migrations are applied |

`checks.run` and `core.ingest_run` also have a `job_id`.

## Tests and CI

The tests never touch the working database: `tests/conftest.py` makes `<database>_test` on the same server from the
migrations for every run, and CTIS and the model are faked. Without a reachable server the database tests are
skipped.

```bash
uv run pytest
```

GitHub Actions:

- `.github/workflows/tests.yml`, on every push and pull request: ruff (`ruff check`, `ruff format --check`) and
  the whole test suite, against a Postgres service of its own.
- `.github/workflows/docs.yml`, on every push and pull request: a strict build of this site; pushes to `main` also
  publish it to GitHub Pages.
- `.github/workflows/image.yml`, on every push to `main` (each merged pull request) and by hand: the tests, then
  the image to `ghcr.io/shmarlya/trialwatch` (`sha-<commit>`, and `latest` from `main`).
- Started by hand, calling CTIS or the model: `eval-short.yml` and `eval-full.yml` (gold evaluations, sharing
  `eval-shared.yml`) and `gold-snapshot.yml` (records the frozen snapshot); see
  [gold evaluations](sources-and-gold.md#gold-evaluations-ci).

## Code style

The rules are in [STYLE.md](../STYLE.md): code as simple as possible. Ruff checks what a tool can
(`pyproject.toml`); the pre-commit hook runs it before each commit. One-time setup:

```bash
uv run pre-commit install
```

```bash
uv run ruff check
```

```bash
uv run ruff format --check
```

Files written before ruff are listed under `[tool.ruff.format] exclude` in `pyproject.toml`; each is formatted, and
leaves the list, in the refactor that rewrites it.

## Docs

The docs are markdown: [README.md](../README.md), the pages in `docs/`, the [glossary](glossary.md) and the
decisions in `docs/adr/`. Diagrams are Mermaid, drawn by GitHub and by the docs site. The site is built by MkDocs
Material (`mkdocs.yml`; `tools/site_hooks.py` adds README.md, STYLE.md and the benchmark data's README as pages, and
sends links to the decisions, which stay in the repo only, to GitHub). Every push to `main` publishes it to
https://shmarlya.github.io/trialwatch/. Preview it locally at http://127.0.0.1:8000/trialwatch/ with:

```bash
uv run --group docs mkdocs serve
```

## Runbook

- **A job failed.** `/admin/jobs` shows its error and progress per attempt. From the terminal:
  `uv run trialwatch jobs list --status failed`, then `uv run trialwatch jobs retry N`.
- **Run the refresh now.** `uv run trialwatch jobs refresh` queues one.
- **Checks are held.** This month's spend reached the cap on `/admin/spend`: raise it, or wait for next month.
- **Locked out.** `uv run trialwatch user password EMAIL`, or `user add` a new admin.
- **A page is slow, or gives up.** A page's statement is cancelled after 20 s (`db.WEB_STATEMENT_TIMEOUT`), so
  the page shows an error instead of holding a connection every page needs. Which statements take the time:
  `SELECT calls, round(mean_exec_time) AS ms, left(query, 120) FROM pg_stat_statements ORDER BY total_exec_time
  DESC LIMIT 20`. To time every page against a copy of the data (a restored backup, never production itself):
  `DATABASE_URL=… uv run python tools/page_timings.py` (it signs in as an admin it adds to that database, with a
  new random password each run, and disables again at the end).
- **The reports' numbers lag behind.** They are kept (`checks.reported_trial*`) and worked out again after each
  job and within a minute of a change on the site; `checks.report_refresh` says when they last were and how
  long it took. A row in `checks.report_change` is a change still to count.
- **Someone reports an error page.** Its reference is in the log line `unhandled error, reference …`: on
  `/admin/health`, under Warnings and errors (search the page for it), with its traceback. With Grafana it is also the
  request's trace id: Explore, Tempo, finds the trace, and Loki the log line.
- **An alert fired.** Its description says where to look; the dashboards of the same name show what led up to it.
- **The worker stopped.** `docker compose ps worker`, `docker compose logs worker`; `docker compose up -d worker`.
  A job it was running goes back to the queue once its heartbeat lapses.
- **A transfer failed, or a document has no text.** The worker's log (Coolify: the worker's **Logs**; or
  `docker compose logs worker`) has a line per trial and per file read. `trialwatch.ingest`:
  `transfer ctis <key> complete in 12 s`, or `… failed in 53 s: file 2faf65aa10d3: LimitReachedError: …` with
  every error of that trial. `trialwatch.pages`: `file <sha> read: 799 pages (5.7 MB, 16 s, child peak 590 MB)`,
  `file <sha> can't be read (…): <pypdf's error>`, or `file <sha> not read after 40 s: the process reading its
  text was killed, most likely out of memory`. Search the log for `failed in` or `not read`; the file's sha is
  on the trial's page under Documents.
- **Reset the database** (until the first deploy): back it up first (on a server the newest file in
  `data/backups/`; elsewhere `docker compose exec db pg_dump -U <user> -Fc <database> > data/backups/<date>.dump`), then
  `docker compose down -v` and `docker compose run --rm migrate`, and reload: `geo load`, `vocab load`,
  `source sync ctis`, `source transfer ctis --which recruiting`, `search annotate`, `check evidence`.

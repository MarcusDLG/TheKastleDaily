# The Kastle Daily

A self-hosted, personalized daily newspaper designed for
delivery to Amazon Kindle.

The application collects approved news sources,
ranks relevant stories, generates evidence-backed editorial
content and delivers one daily EPUB edition containing
approximately 15 articles.

## Project status

The pipeline is live on a Synology DS220+: editions build and
deliver daily at 07:00 America/New_York to multiple Kindle
recipients. Any link forwarded to the intake mailbox is pinned into
the next edition. The web admin dashboard provides feed management,
editorial tuning and recipient management. The test suite
holds 193 automated regression tests; the container image is
public at `ghcr.io/marcusdlg/kastle-daily` (multi-arch).
M00 initialization and feasibility assessments were accepted
in PR #1 at `b0acc98`.

Formal EPUBCheck validation of the pipeline build is still
outstanding.

Persistence uses SQLite in a single long-running worker
container; PostgreSQL, the FastAPI service and one-shot
Compose jobs were removed in the simplification pass (see
[Architecture](docs/ARCHITECTURE.md)). The M02 PostgreSQL
runbook is retained for history only.

Full Master Execution Plan Revision 4.0 reconciliation
remains outstanding.

## Architecture

One `worker` container runs `python -m app.schedule`. It
wakes every fifteen minutes and, once the configured edition
time (07:00 America/New_York) has passed, executes the
pipeline once for that calendar day, with at most three
attempts:

1. Alembic migrations.
2. Source registration and RSS/Atom ingestion.
3. Editorial selection: configured section weights via
   largest-remainder rounding, one reserved
   sim-racing/maker/radio slot, coverage-floor gate.
4. Evidence acquisition (bounded HTTPS fetch, trafilatura
   extraction, `og:image` story photos under
   `editions/photos/`) and drafting. The default template
   generator needs no credentials; setting `OPENAI_API_KEY`
   switches to an OpenAI adapter with a per-edition cost cap.
5. EPUB edition build with a generated masthead cover and
   contract validation, persisted beside the database at
   `editions/<edition-date>.epub`.
6. Delivery: a persistent SMTP outbox submits the edition to
   each configured Kindle recipient with bounded retries;
   ambiguous submissions are held for manual reconciliation.

SQLite lives on a named volume at `/data/kastle.db` (WAL
mode, single writer); backup is a file copy. Rendered EPUBs
and story photos are rebuildable artifacts and excluded
from the backup contract. Scheduler state and the health heartbeat live in
`run-state.json` beside the database; the deduplicated operations alert
outbox lives beside it in `alert-state.json`. The container
publishes no ports and runs non-root with a read-only root
filesystem.

## Technology

- Python 3.12, standard library first.
- SQLite (single file, WAL mode) with SQLAlchemy and Alembic.
- feedparser for ingestion; trafilatura for evidence
  extraction.
- Docker and Docker Compose.
- GitHub Actions and GHCR.
- Synology DS220+ target host.
- RSS and Atom feeds, YouTube Data API (supplemental) and
  OpenAI API.
- EPUB and Amazon Send to Kindle over SMTP.
- Stdlib-web admin dashboard (phases 1-4 implemented).
- Future MCP integration.

Instagram is excluded.

## Setup

Prerequisites: Docker with Compose on any always-on host —
a home server, NAS, Raspberry Pi, or small VPS. The image is
multi-arch (amd64 + arm64) and public, so no build step and
no registry login are needed. Hosting it for someone else is
the compressed two-file path in [DEPLOY.md](docs/DEPLOY.md);
this section is the full operator reference.

### 1. Configure `.env`

    cp .env.example .env

Fill in the delivery credentials; everything else has a
working default:

| Variable | Purpose |
|---|---|
| `KASTLE_APP_IMAGE` | Set to `ghcr.io/marcusdlg/kastle-daily:latest` to run the published image instead of building locally |
| `SMTP_HOST` / `SMTP_PORT` | Submission endpoint — `smtp.gmail.com` / `465` for Gmail |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | The sender account — a Gmail **app password**, never the login password |
| `KINDLE_ADDRESS` | One `@kindle.com` address, or comma-separated for several |
| `ALERT_EMAIL` | Optional — operations alert recipient(s), comma-separated; empty disables alerts |
| `INTAKE_ALLOWED_SENDERS` | Optional — comma-separated email addresses allowed to pin links by forwarding them to the sender mailbox; empty disables intake |
| `OPENAI_API_KEY` | Optional — model-drafted editorial copy; empty falls back to the local template generator |
| `OPENAI_MODEL` | Default `gpt-6.1-terra` |
| `OPENAI_REASONING_EFFORT` | `none`/`low`/`medium`/`high`/`xhigh`/`max` — default `low` |
| `OPENAI_MAX_COST_USD` | Per-edition cost cap, default `0.50` — drafting declines past the cap |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Optional — enables the admin dashboard's write surfaces; unset is read-only |
| `SECRETS_BACKEND` / `SECRETS_PREFIX` | Optional — `aws` resolves secrets from AWS Secrets Manager instead of `.env` ([SECRETS.md](docs/SECRETS.md)) |

### 2. Gmail app password

Google account → Security → 2-Step Verification → App
passwords → create one. The 16-character password is
`SMTP_PASSWORD`; `SMTP_USERNAME` is the full Gmail address.

### 3. Kindle address and approved sender

Each Kindle has a receive address: Amazon → Manage Your
Content and Devices → Devices → the device → its `@kindle.com`
email. In the same account, open Preferences → Personal
Document Settings → *Approved Personal Document E-mail List*
and **add the Gmail sender address**. Every recipient's Amazon
account needs this — without it Amazon discards editions
silently after accepting them.

### 4. Email intake (optional)

Forward any link to the sender mailbox —
`you+intake@gmail.com` works out of the box via Gmail's plus-alias —
and it is pinned into the next edition: full extraction, the same
evidence-backed drafting, leading the paper ahead of the quota-selected
stories (up to three per edition). Only mail from
`INTAKE_ALLOWED_SENDERS` is processed; everything else is ignored.
Requires IMAP enabled on the Gmail account (on by default) — the same
app password covers it.

### 5. OpenAI (optional)

Create a key at platform.openai.com → API keys. With
`OPENAI_API_KEY` set, stories are drafted by the model with
evidence-grounded copy at a cost of a few cents per edition,
hard-capped by `OPENAI_MAX_COST_USD`. Without it the pipeline
still runs end to end — the template generator produces
simpler copy at zero cost, which makes it a good first-run
smoke test.

### 6. First run

```sh
docker compose pull          # uses the published image when KASTLE_APP_IMAGE is set
docker compose up -d
docker compose exec worker python -m app.schedule --once
```

The pass takes a few minutes: ingestion across the registry,
selection, drafting, EPUB build, delivery. The final JSON
line is the report — look for `"edition": {"status":
"validated"…}` (or `already_validated` on repeat runs) and
`"outbox": {"smtp_accepted": …}`. The EPUB arrives on the
Kindle within minutes when the approved-sender step is in
place; the admin dashboard's delivery column is the ongoing
proof.

## Operations alerts

Set `ALERT_EMAIL` to an owner address (or comma-separated addresses) and
the worker uses the same authenticated SMTP account to notify you when a
problem needs manual attention:

- the scheduled edition pipeline exhausts its three automatic attempts;
- a cron/systemd `--once` pipeline run fails;
- a validated edition has no enabled delivery recipients;
- a delivery reaches terminal `failed` or `ambiguous`, including a
  crashed send reconciled as ambiguous;
- the outbox drain itself errors;
- the container remains running but the scheduler heartbeat goes stale.

Alerts are plaintext and deliberately omit credentials, recipient
addresses and exception messages that may contain sensitive details.
Pending alerts persist in `alert-state.json` and retry on each scheduler
wake, so a temporary SMTP outage does not lose them. When the scheduler
itself is wedged, the healthcheck that detects the stale heartbeat also
attempts delivery. Each edition or delivery issue key is sent once;
transient delivery retries do not alert while they may still recover.

Validate the configuration without waiting for a failure:

```sh
docker compose exec worker python -m app.alerts --test
```

The command prints only a sanitized status and exits nonzero if the
test message is not accepted. Alerting shares the delivery SMTP account,
so it cannot report a total SMTP authentication/outage condition until
that account works again; a dead host, dead Docker daemon, or crashed
worker also cannot send its own notification. Those cases require an
external watchdog, while the stale-heartbeat alert covers the important
case of a container that is alive but wedged.

## Container operations

All state lives in the `kastle-data` volume (`/data/kastle.db`,
`editions/`, `run-state.json`, `alert-state.json`,
`editorial.yaml`); the image is stateless. Development builds come from
the local Dockerfile;
production deployments pull the public multi-arch image
(`ghcr.io/marcusdlg/kastle-daily:latest`) via
`KASTLE_APP_IMAGE` in `.env` — see [DEPLOY.md](docs/DEPLOY.md).

Worker lifecycle:

```sh
docker compose build            # build the image locally (dev)
docker compose up -d            # start the worker daemon
docker compose ps               # container status + health
docker compose logs -f worker   # follow the pipeline logs
docker compose down             # stop everything
```

The worker wakes every fifteen minutes; the edition fires once
per calendar day after the configured edition time. To run the
full pipeline immediately (ingest through delivery):

```sh
docker compose exec worker python -m app.schedule --once
```

`--once` is idempotent: unchanged content reports
`already_validated`/`exists` instead of rebuilding or
redelivering. The final JSON line reports selection, drafting,
edition, delivery, outbox and retention results. Delivery
state machine detail lives in [DELIVERY.md](docs/DELIVERY.md).

Health and inspection:

```sh
docker compose exec worker python -m app.health   # heartbeat probe (compose healthcheck)
docker compose exec worker python -m app.schedule --help
```

Updates:

```sh
docker compose pull && docker compose up -d   # pick up a new published image
```

Every merge to `main` publishes a fresh multi-arch `:latest` after the
full validation suite passes — the tag is a CI-gated release channel,
with immutable `sha-<commit>` tags for rollback. `scripts/nas/update.sh`
automates the pull/recreate/verify cycle for unattended hosts (cron or
manual; see [docs/DEPLOY.md](docs/DEPLOY.md#unattended-upgrades-the-nas-pattern)).

## Admin dashboard

An operations web page runs as an opt-in second container on the
same volume (the worker itself never publishes a port):

```sh
docker compose --profile admin up -d admin
```

Open `http://localhost:8080` — published on host loopback only
(`127.0.0.1`). On a remote host, reach it without opening any
port:

```sh
ssh -L 8080:localhost:8080 you@host
```

What it shows: editions with per-recipient delivery status and
attempt counts, the latest drafting run with decoded block
reasons, feed health with failure streaks, and article/source
statistics.

What it writes, per row or form:

- **Feeds** — add a source, flip approval between
  pending/approved/disabled.
- **Editorial** — target article count, edition time, timezone,
  and per-genre weights; saves take effect on the next edition
  without a restart.
- **Recipients** — add Kindle addresses, enable/disable them, and
  resend the latest edition per address. `KINDLE_ADDRESS` in
  `.env` additively seeds the registry on every pipeline pass;
  removal and disabling are dashboard-owned.

Write access is controlled by `ADMIN_PASSWORD` (with optional
`ADMIN_USERNAME`): when set, HTTP Basic auth gates everything
except `/healthz` and forms carry a CSRF token; when unset, the
dashboard is read-only. Stop the dashboard with
`docker compose --profile admin stop admin`.

## Local development

Use Python 3.12.

Create and activate a virtual environment:

    python3.12 -m venv .venv
    source .venv/bin/activate

Install locked development dependencies:

    python -m pip install \
      --require-hashes \
      --only-binary=:all: \
      -r requirements-dev.txt

Run automated regression:

    python -m pytest

No secrets are needed for local development or CI — empty
delivery/OpenAI values keep those stages inert.

Run the pipeline once end to end against a local database:

    python -m app.schedule --once

Run the SQLite persistence and ingestion acceptance checks with
`bash scripts/database/acceptance.sh`.

## Documentation

- [Project status](docs/PROJECT_STATUS.md)
- [M02 plan and database runbook](docs/M02.md) (superseded)
- [RSS ingestion pilot](docs/RSS_INGESTION.md)
- [Editorial selection](docs/EDITORIAL_SELECTION.md)
- [Editorial drafting](docs/EDITORIAL_DRAFTING.md)
- [EPUB edition build](docs/EPUB_EDITION.md)
- [Delivery outbox](docs/DELIVERY.md)
- [Web administration](docs/WEB_ADMIN.md)
- [Deploy your own](docs/DEPLOY.md)
- [Cloud deployment](docs/CLOUD_DEPLOY.md)
- [Secrets management](docs/SECRETS.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Security](docs/SECURITY.md)
- [External integrations](docs/INTEGRATIONS.md)
- [Testing](docs/TESTING.md)

## Authorization

Merging, container publication and NAS deployment require
explicit project owner approval.

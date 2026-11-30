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
recipients. The web admin dashboard provides feed management,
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
`run-state.json` beside the database. The container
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

Create `.env` from `.env.example` for any real deployment.
SMTP and Kindle variables enable delivery; `OPENAI_API_KEY`
enables model drafting. Empty values keep those stages
inert. No secrets are needed for local development or CI.

Run the pipeline once end to end against a local database:

    python -m app.schedule --once

Run the SQLite persistence and ingestion acceptance checks with
`bash scripts/database/acceptance.sh`.

## Container operations

All state lives in the `kastle-data` volume (`/data/kastle.db`,
`editions/`, `run-state.json`, `editorial.yaml`); the image is
stateless. Development builds come from the local Dockerfile;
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

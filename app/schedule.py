"""Run the daily newspaper pipeline on a schedule.

One worker produces at most one edition per America/New_York calendar day,
at the configured edition time (default 07:00 local). Wake-ups recompute
the local time on every pass, so both DST transitions need no special
casing. Run state lives in a small JSON file next to the database; the
pipeline stages themselves are idempotent (ingestion deduplicates, edition
dates are unique).

`python -m app.schedule` loops forever (the container entrypoint).
`python -m app.schedule --once` runs the pipeline immediately, regardless
of the clock, and exits.
"""

import argparse
import json
import time
from datetime import UTC, date, datetime, time as dtime
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import yaml

POLL_CAP_SECONDS = 900
MAX_ATTEMPTS_PER_EDITION = 3


def edition_config(config_path=None):
    if config_path is not None:
        config = yaml.safe_load(Path(config_path).read_text())
    else:
        from app.config import load_editorial_config

        config = load_editorial_config()
    zone = ZoneInfo(config["timezone"])
    raw = config.get("edition_time", "07:00")
    hour, minute = (int(part) for part in str(raw).split(":")[:2])
    return zone, dtime(hour, minute)


def state_path() -> Path:
    from app.database import database_path

    db = database_path()
    base = Path(db).parent if db != ":memory:" else Path(".")
    return base / "run-state.json"


def alert_state_path_for(path: Path) -> Path:
    """The alert outbox sibling for a scheduler state file."""
    return path.with_name("alert-state.json")


def alert_state_path() -> Path:
    """The operations alert outbox, kept separate from the heartbeat state."""
    return alert_state_path_for(state_path())


def read_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_state(path: Path, **fields) -> None:
    state = read_state(path) | fields | {"wake": datetime.now(UTC).isoformat()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(path)


def queue_edition_alert(path: Path, edition_date: str, issue: str, detail: str) -> dict:
    """Deduplicatively queue the single operations alert for an edition."""
    from app.alerts import queue_alert_safely

    return queue_alert_safely(
        path,
        f"edition:{edition_date}",
        f"Kastle Daily edition {edition_date} needs attention",
        "The Kastle Daily needs attention.\n\n"
        f"Issue: {issue}\n"
        f"Edition date: {edition_date}\n"
        f"Detail: {detail}\n\n"
        "Inspect the admin dashboard and worker logs for the failing stage. "
        "This alert is intentionally sent once per edition.",
    )


def outbox_problems(outbox: dict) -> list[str]:
    """Actionable terminal outbox states from one drain result."""
    if not isinstance(outbox, dict):
        return []
    if outbox.get("status") == "error":
        return [f"outbox drain error ({outbox.get('error', 'unknown')})"]

    problems = []
    failed = int(outbox.get("failed") or 0)
    ambiguous = int(outbox.get("ambiguous") or 0)
    reconciled = int(outbox.get("reconciled") or 0)
    if failed:
        problems.append(f"{failed} delivery row(s) reached a terminal failed state")
    if ambiguous:
        problems.append(
            f"{ambiguous} delivery row(s) are ambiguous and need reconciliation"
        )
    if reconciled:
        problems.append(
            f"{reconciled} interrupted send(s) were reconciled as ambiguous"
        )
    return problems


def queue_report_alerts(report: dict, path: Path) -> dict | None:
    """Queue delivery/recipient problems visible in a pipeline report."""
    from app.alerts import queue_alert_safely

    selection = report.get("selection") or {}
    day = str(
        selection.get("edition_date")
        or datetime.now(UTC).date().isoformat()
    )
    delivery = report.get("delivery") or {}
    problems = []
    if delivery.get("reason") == "no_enabled_recipients":
        problems.append("a validated edition has no enabled delivery recipients")
    problems.extend(outbox_problems(report.get("outbox") or {}))
    if not problems:
        return None

    return queue_alert_safely(
        path,
        f"delivery:{day}",
        "Kastle Daily delivery needs attention",
        "The Kastle Daily needs attention.\n\n"
        f"Issue: delivery pipeline problem\nDetected on: {day}\nDetail: "
        + "; ".join(problems)
        + "\n\nInspect the admin dashboard's delivery and recipient sections. "
        "Ambiguous deliveries must be reconciled before resending because the "
        "SMTP server may already have accepted them.",
    )


def record_failed_attempt(path: Path, due: str, attempts: int, error: Exception) -> int:
    """Record one scheduled failure and alert only when retries are exhausted."""
    failed_attempts = attempts + 1
    write_state(
        path,
        failed_date=due,
        failed_attempts=failed_attempts,
        last_outcome=f"failed: {type(error).__name__}",
    )
    if failed_attempts >= MAX_ATTEMPTS_PER_EDITION:
        queue_edition_alert(
            alert_state_path_for(path),
            due,
            "edition pipeline failed",
            f"failed after {failed_attempts} automatic attempts; "
            f"last error type was {type(error).__name__}",
        )
    return failed_attempts


def edition_due(now_utc: datetime, last_edition: str | None, zone, at) -> str | None:
    """Return today's edition date (ISO) when it is due, else None."""
    local = now_utc.astimezone(zone)
    if local < datetime.combine(local.date(), at, zone):
        return None
    today = local.date().isoformat()
    return today if last_edition != today else None


def run_pipeline() -> None:
    """Migrate, register, ingest, select, draft, build, and deliver the edition."""
    from alembic.config import main as alembic_main

    from app.build import build_edition, editions_dir, latest_succeeded_run
    from app.database import database_engine, session_factory
    from app.delivery import (
        destinations,
        drain_safely,
        ensure_delivery,
        sync_recipients,
    )
    from app.drafting import run_drafting
    from app.ingest import ingest_sources
    from app.intake import poll_intake_safely
    from app.models import Edition
    from app.openai import openai_generator
    from app.pilot import register_sources
    from app.retention import prune
    from app.selection import build_plan

    alembic_main(argv=["upgrade", "head"])
    engine = database_engine()
    try:
        with engine.begin() as connection:
            register_sources(connection)
        # Additive env → registry sync runs every pass, so a disabled
        # address the admin removed stays removed.
        with session_factory(engine)() as session:
            sync_recipients(session)
            session.commit()
        ingest_sources(session_factory(engine))
        intake = poll_intake_safely(session_factory(engine))
        plan = build_plan(engine=engine)
        if plan["coverage_floor_met"]:
            with session_factory(engine)() as session:
                drafting = run_drafting(session, plan, generator=openai_generator())
                session.commit()
        else:
            drafting = {"status": "skipped", "reason": "coverage_floor_unmet"}

        # Building runs off the persisted run, so it also resumes a pass
        # that drafted successfully but failed before the EPUB landed.
        edition = {"status": "skipped", "reason": "no_drafted_run"}
        with session_factory(engine)() as session:
            run = latest_succeeded_run(session, date.fromisoformat(plan["edition_date"]))
            if run is not None:
                edition = build_edition(session, run, editions_dir())
                session.commit()
        delivery = {"status": "skipped", "reason": "not_applicable"}
        if edition.get("edition_id") and edition.get("status") in {
            "validated",
            "already_validated",
        }:
            with session_factory(engine)() as session:
                dests = destinations(session)
                row = session.get(Edition, UUID(edition["edition_id"]))
                if row is not None:
                    if dests:
                        queued = 0
                        for dest in dests:
                            _, created = ensure_delivery(session, row, dest)
                            queued += int(created)
                        session.commit()
                        delivery = {
                            "status": "queued" if queued else "exists",
                            "destinations": len(dests),
                        }
                    else:
                        delivery = {
                            "status": "skipped",
                            "reason": "no_enabled_recipients",
                        }
        outbox = drain_safely(engine)
        with session_factory(engine)() as session:
            retention = prune(session, editions_dir())
            session.commit()
        report = {
            "intake": intake,
            "selection": plan,
            "drafting": drafting,
            "edition": edition,
            "delivery": delivery,
            "outbox": outbox,
            "retention": retention,
        }
        queue_report_alerts(report, alert_state_path())
        print(json.dumps(report, default=str, indent=2))
        if not plan["coverage_floor_met"]:
            raise RuntimeError("Selection coverage floor unmet")
        if drafting.get("status") == "failed":
            raise RuntimeError(
                "Drafting produced no renderable stories: "
                f"{drafting.get('error') or 'no_renderable_stories'}"
            )
        if edition["status"] == "failed":
            raise RuntimeError(f"Edition build failed: {edition['error']}")
    finally:
        engine.dispose()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--once", action="store_true", help="run the pipeline now, then exit"
    )
    args = parser.parse_args(argv)
    zone, at = edition_config()
    path = state_path()

    from app.alerts import drain_alerts_safely
    from app.delivery import drain_safely

    if args.once:
        today = datetime.now(UTC).astimezone(zone).date().isoformat()
        try:
            run_pipeline()
        except Exception as error:
            queue_edition_alert(
                alert_state_path(),
                today,
                "pipeline run failed",
                f"the manual or cron-driven run failed with error type "
                f"{type(error).__name__}",
            )
            drain_alerts_safely(alert_state_path())
            raise
        write_state(path, last_edition=today, last_outcome="manual")
        drain_alerts_safely(alert_state_path())
        return 0

    while True:
        state = read_state(path)
        due = edition_due(datetime.now(UTC), state.get("last_edition"), zone, at)
        if due:
            attempts = (
                state.get("failed_attempts", 0) if state.get("failed_date") == due else 0
            )
            if attempts >= MAX_ATTEMPTS_PER_EDITION:
                write_state(path, last_outcome=f"exhausted:{due}")
                queue_edition_alert(
                    alert_state_path(),
                    due,
                    "edition pipeline failed",
                    "the automatic retry budget is exhausted; "
                    "inspect the worker logs for the terminal failure",
                )
            else:
                try:
                    run_pipeline()
                except Exception as error:  # a failed edition must not kill the worker
                    record_failed_attempt(path, due, attempts, error)
                else:
                    write_state(
                        path, last_edition=due, failed_attempts=0,
                        last_outcome="succeeded",
                    )
        else:
            write_state(path)
        # Due deliveries retry on every wake, not just edition days.
        outbox = drain_safely()
        local_day = datetime.now(UTC).astimezone(zone).date().isoformat()
        queue_report_alerts(
            {"selection": {"edition_date": local_day}, "outbox": outbox},
            alert_state_path(),
        )
        drain_alerts_safely(alert_state_path())
        time.sleep(POLL_CAP_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())

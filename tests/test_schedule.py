import json
from datetime import UTC, datetime, time as dtime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app import schedule
from app.models import Base

ZONE = ZoneInfo("America/New_York")
AT = dtime(7, 0)


def utc(local_iso):
    return datetime.fromisoformat(local_iso).replace(tzinfo=ZONE).astimezone(UTC)


def test_not_due_before_edition_time():
    assert schedule.edition_due(utc("2026-11-25T06:59"), None, ZONE, AT) is None


def test_due_after_edition_time_when_never_run():
    assert schedule.edition_due(utc("2026-11-25T07:00"), None, ZONE, AT) == "2026-11-25"


def test_suppressed_after_success():
    assert (
        schedule.edition_due(utc("2026-11-25T09:00"), "2026-11-25", ZONE, AT) is None
    )


def test_catch_up_when_worker_starts_late():
    assert schedule.edition_due(utc("2026-11-25T18:30"), "2026-11-24", ZONE, AT) == (
        "2026-11-25"
    )


def test_spring_forward_still_fires_at_seven_local():
    # 2026-03-08: 02:00 jumps to 03:00 in America/New_York.
    assert (
        schedule.edition_due(utc("2026-03-08T07:00"), "2026-03-07", ZONE, AT)
        == "2026-03-08"
    )
    assert schedule.edition_due(utc("2026-03-08T06:30"), "2026-03-07", ZONE, AT) is None


def test_fall_back_does_not_double_fire():
    # 2026-11-01: 02:00 repeats in America/New_York.
    assert (
        schedule.edition_due(utc("2026-11-01T07:00"), "2026-10-31", ZONE, AT)
        == "2026-11-01"
    )
    assert (
        schedule.edition_due(utc("2026-11-01T08:00"), "2026-11-01", ZONE, AT) is None
    )


def test_state_round_trip_and_corruption_tolerance(tmp_path):
    path = tmp_path / "run-state.json"
    schedule.write_state(path, last_edition="2026-11-25", last_outcome="succeeded")
    state = schedule.read_state(path)
    assert state["last_edition"] == "2026-11-25"
    assert "wake" in state

    path.write_text("{ not json")
    assert schedule.read_state(path) == {}


def test_once_run_suppresses_the_scheduled_edition(tmp_path, monkeypatch):
    monkeypatch.setenv("KASTLE_DB", str(tmp_path / "kastle.db"))
    monkeypatch.setattr(schedule, "run_pipeline", lambda: None)
    assert schedule.main(["--once"]) == 0

    state = schedule.read_state(schedule.state_path())
    today = datetime.now(UTC).astimezone(ZONE).date().isoformat()
    assert state["last_outcome"] == "manual"
    assert state["last_edition"] == today
    assert schedule.edition_due(datetime.now(UTC), state["last_edition"], ZONE, AT) is None


def test_failed_attempts_are_counted_per_edition(tmp_path):
    path = tmp_path / "run-state.json"
    schedule.write_state(path, failed_date="2026-11-25", failed_attempts=1)
    schedule.write_state(path, failed_date="2026-11-25", failed_attempts=2)
    assert schedule.read_state(path)["failed_attempts"] == 2

    # A new edition day resets the retry budget.
    schedule.write_state(path, last_edition="2026-11-25", failed_attempts=0)
    assert schedule.read_state(path)["failed_attempts"] == 0


def test_failed_drafting_fails_the_pipeline_after_reporting(
    tmp_path, monkeypatch, capsys
):
    import alembic.config
    import app.build
    import app.database
    import app.delivery
    import app.drafting
    import app.ingest
    import app.intake
    import app.openai
    import app.pilot
    import app.retention
    import app.selection

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    monkeypatch.setenv("KASTLE_DB", str(tmp_path / "kastle.db"))
    monkeypatch.setattr(alembic.config, "main", lambda argv: None)
    monkeypatch.setattr(app.database, "database_engine", lambda: engine)
    monkeypatch.setattr(app.pilot, "register_sources", lambda connection: None)
    monkeypatch.setattr(app.delivery, "sync_recipients", lambda session: None)
    monkeypatch.setattr(app.ingest, "ingest_sources", lambda factory: {"status": "ingested"})
    monkeypatch.setattr(
        app.intake, "poll_intake_safely", lambda factory: {"status": "succeeded"}
    )
    monkeypatch.setattr(
        app.selection,
        "build_plan",
        lambda engine: {"edition_date": "2026-11-25", "coverage_floor_met": True},
    )
    monkeypatch.setattr(app.openai, "openai_generator", lambda: None)
    monkeypatch.setattr(
        app.drafting,
        "run_drafting",
        lambda session, plan, generator: {
            "edition_date": plan["edition_date"],
            "status": "failed",
            "error": "stories_blocked",
            "drafted": 0,
            "blocked": 10,
        },
    )
    monkeypatch.setattr(app.build, "latest_succeeded_run", lambda session, day: None)
    monkeypatch.setattr(app.delivery, "drain_safely", lambda engine: {"status": "drained"})
    monkeypatch.setattr(
        app.retention, "prune", lambda session, directory: {"status": "pruned"}
    )

    with pytest.raises(RuntimeError, match="no renderable stories"):
        schedule.run_pipeline()

    report = json.loads(capsys.readouterr().out)
    assert report["drafting"]["status"] == "failed"
    assert report["drafting"]["error"] == "stories_blocked"
    assert report["edition"] == {"status": "skipped", "reason": "no_drafted_run"}


def test_scheduled_failure_alert_waits_for_retry_exhaustion(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "run-state.json"
    alert_path = tmp_path / "alert-state.json"

    assert (
        schedule.record_failed_attempt(
            path, "2026-11-25", 0, RuntimeError("secret detail")
        )
        == 1
    )
    assert not alert_path.exists()
    assert (
        schedule.record_failed_attempt(
            path, "2026-11-25", 1, RuntimeError("secret detail")
        )
        == 2
    )
    assert not alert_path.exists()

    assert (
        schedule.record_failed_attempt(
            path, "2026-11-25", 2, RuntimeError("secret detail")
        )
        == 3
    )
    scheduler_state = schedule.read_state(path)
    assert "alerts" not in scheduler_state
    assert scheduler_state["failed_attempts"] == 3
    state = schedule.read_state(alert_path)
    alert = state["alerts"]["pending"]["edition:2026-11-25"]
    assert alert["subject"] == "Kastle Daily edition 2026-11-25 needs attention"
    assert "failed after 3 automatic attempts" in alert["body"]
    assert "RuntimeError" in alert["body"]
    assert "secret detail" not in alert["body"]


def test_terminal_outbox_states_queue_a_delivery_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "alert-state.json"
    report = {
        "selection": {"edition_date": "2026-11-25"},
        "delivery": {"status": "exists"},
        "outbox": {
            "status": "drained",
            "failed": 1,
            "ambiguous": 1,
            "reconciled": 1,
        },
    }

    result = schedule.queue_report_alerts(report, path)
    assert result["status"] == "queued"
    alert = schedule.read_state(path)["alerts"]["pending"]["delivery:2026-11-25"]
    assert alert["subject"] == "Kastle Daily delivery needs attention"
    assert "terminal failed state" in alert["body"]
    assert "ambiguous" in alert["body"]
    assert "reconciled" in alert["body"]


def test_reconciled_crashed_send_queues_a_delivery_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "alert-state.json"
    report = {
        "selection": {"edition_date": "2026-11-25"},
        "delivery": {"status": "exists"},
        "outbox": {"status": "drained", "reconciled": 1},
    }

    result = schedule.queue_report_alerts(report, path)
    assert result["status"] == "queued"
    alert = schedule.read_state(path)["alerts"]["pending"]["delivery:2026-11-25"]
    assert "ambiguous" in alert["body"]
    assert "reconciled" in alert["body"]


def test_transient_outbox_retries_do_not_queue_an_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "alert-state.json"
    report = {
        "selection": {"edition_date": "2026-11-25"},
        "outbox": {"status": "drained", "claimed": 1, "retried": 1},
    }
    assert schedule.queue_report_alerts(report, path) is None
    assert "alerts" not in schedule.read_state(path)


def test_validated_edition_without_recipients_queues_an_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "alert-state.json"
    report = {
        "selection": {"edition_date": "2026-11-25"},
        "delivery": {"status": "skipped", "reason": "no_enabled_recipients"},
        "outbox": {"status": "drained"},
    }
    result = schedule.queue_report_alerts(report, path)
    assert result["status"] == "queued"
    alert = schedule.read_state(path)["alerts"]["pending"]["delivery:2026-11-25"]
    assert "no enabled delivery recipients" in alert["body"]


def test_coverage_floor_failure_fails_the_pipeline_after_reporting(
    tmp_path, monkeypatch, capsys
):
    import alembic.config
    import app.build
    import app.database
    import app.delivery
    import app.drafting
    import app.ingest
    import app.intake
    import app.pilot
    import app.retention
    import app.selection

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    monkeypatch.setenv("KASTLE_DB", str(tmp_path / "kastle.db"))
    monkeypatch.setattr(alembic.config, "main", lambda argv: None)
    monkeypatch.setattr(app.database, "database_engine", lambda: engine)
    monkeypatch.setattr(app.pilot, "register_sources", lambda connection: None)
    monkeypatch.setattr(app.delivery, "sync_recipients", lambda session: None)
    monkeypatch.setattr(app.ingest, "ingest_sources", lambda factory: {"status": "ingested"})
    monkeypatch.setattr(
        app.intake, "poll_intake_safely", lambda factory: {"status": "succeeded"}
    )
    monkeypatch.setattr(
        app.selection,
        "build_plan",
        lambda engine: {
            "edition_date": "2026-11-25",
            "coverage_floor_met": False,
            "shortfall": 14,
        },
    )

    def drafting_must_not_run(*args, **kwargs):
        raise AssertionError("drafting ran despite the coverage floor")

    monkeypatch.setattr(app.drafting, "run_drafting", drafting_must_not_run)
    monkeypatch.setattr(app.build, "latest_succeeded_run", lambda session, day: None)
    monkeypatch.setattr(app.delivery, "drain_safely", lambda engine: {"status": "drained"})
    monkeypatch.setattr(
        app.retention, "prune", lambda session, directory: {"status": "pruned"}
    )

    with pytest.raises(RuntimeError, match="coverage floor"):
        schedule.run_pipeline()

    report = json.loads(capsys.readouterr().out)
    assert report["drafting"] == {
        "status": "skipped",
        "reason": "coverage_floor_unmet",
    }


def test_once_failure_queues_alert_and_attempts_drain(tmp_path, monkeypatch):
    import app.alerts

    monkeypatch.setenv("KASTLE_DB", str(tmp_path / "kastle.db"))
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")

    def fail_pipeline():
        raise RuntimeError("private failure detail")

    drained = []
    monkeypatch.setattr(schedule, "run_pipeline", fail_pipeline)
    monkeypatch.setattr(
        app.alerts,
        "drain_alerts",
        lambda path: drained.append(path) or {"status": "sent"},
    )

    with pytest.raises(RuntimeError, match="private failure"):
        schedule.main(["--once"])

    today = datetime.now(UTC).astimezone(ZONE).date().isoformat()
    alert_path = tmp_path / "alert-state.json"
    assert drained == [alert_path]
    state = json.loads(alert_path.read_text())
    alert = state["alerts"]["pending"][f"edition:{today}"]
    assert alert["subject"] == f"Kastle Daily edition {today} needs attention"
    assert "private failure detail" not in alert["body"]

import json
from datetime import UTC, datetime, timedelta

from app import health


def write_wake(path, when):
    path.write_text(json.dumps({"wake": when.isoformat()}))


def test_missing_state_is_unhealthy(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "state_path", lambda: tmp_path / "run-state.json")
    assert health.main() == 1


def test_fresh_wake_is_healthy(tmp_path, monkeypatch):
    target = tmp_path / "run-state.json"
    write_wake(target, datetime.now(UTC))
    monkeypatch.setattr(health, "state_path", lambda: target)
    assert health.main() == 0


def test_stale_wake_is_unhealthy(tmp_path, monkeypatch):
    target = tmp_path / "run-state.json"
    write_wake(target, datetime.now(UTC) - timedelta(hours=2))
    monkeypatch.setattr(health, "state_path", lambda: target)
    assert health.main() == 1


def test_naive_wake_is_unhealthy(tmp_path, monkeypatch):
    target = tmp_path / "run-state.json"
    write_wake(target, datetime.now(UTC).replace(tzinfo=None))
    monkeypatch.setattr(health, "state_path", lambda: target)
    assert health.main() == 1


def test_stale_wake_queues_a_scheduler_alert(tmp_path, monkeypatch):
    import app.alerts
    from app.schedule import POLL_CAP_SECONDS

    target = tmp_path / "run-state.json"
    stale = datetime.now(UTC) - timedelta(seconds=5 * POLL_CAP_SECONDS)
    write_wake(target, stale)
    monkeypatch.setattr(health, "state_path", lambda: target)
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    monkeypatch.setattr(
        app.alerts, "drain_alerts", lambda path: {"status": "skipped"}
    )

    assert health.main() == 1
    assert json.loads(target.read_text())["wake"] == stale.isoformat()
    state = json.loads((tmp_path / "alert-state.json").read_text())
    key = f"scheduler:{datetime.now(UTC).date().isoformat()}"
    alert = state["alerts"]["pending"][key]
    assert alert["subject"] == "Kastle Daily scheduler needs attention"
    assert "scheduler heartbeat is stale" in alert["body"]

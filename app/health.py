"""Container health check: exit 0 when the scheduler has woken recently."""

import json
import sys
from datetime import UTC, datetime

from app.schedule import POLL_CAP_SECONDS, alert_state_path_for, state_path

STALE_AFTER = 4 * POLL_CAP_SECONDS


def alert_stale_scheduler(path, wake: datetime, age_seconds: float) -> None:
    """Best-effort operations alert for a live but wedged scheduler."""
    from app.alerts import drain_alerts_safely, queue_alert_safely

    today = datetime.now(UTC).date().isoformat()
    alert_path = alert_state_path_for(path)
    queue_alert_safely(
        alert_path,
        f"scheduler:{today}",
        "Kastle Daily scheduler needs attention",
        "The Kastle Daily needs attention.\n\n"
        "Issue: scheduler heartbeat is stale\n"
        f"Last wake: {wake.isoformat()}\n"
        f"Age: {int(age_seconds // 60)} minutes\n\n"
        "The worker process is running, but its scheduling loop has not "
        "advanced. Inspect the container logs and restart the worker if the "
        "state does not recover.",
    )
    drain_alerts_safely(alert_path)


def main() -> int:
    path = state_path()
    try:
        wake = datetime.fromisoformat(json.loads(path.read_text())["wake"])
    except (OSError, ValueError, KeyError):
        return 1
    if wake.tzinfo is None:
        return 1
    age = (datetime.now(UTC) - wake).total_seconds()
    if age < STALE_AFTER:
        return 0
    alert_stale_scheduler(path, wake, age)
    return 1


if __name__ == "__main__":
    sys.exit(main())

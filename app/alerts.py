"""Operational alert email for failures the paper cannot repair itself.

Alerts reuse the delivery SMTP account but are independent of Kindle
recipient delivery. A deduplicated pending-alerts store lives in the
dedicated alert-state.json file, so a temporary SMTP failure does not lose the
notification: every scheduler wake retries pending alerts, while a key
that reached the server is never intentionally sent again.

The module deliberately records and logs exception classes/SMTP codes
only. Recipient addresses, credentials and server banners stay out of
persistent diagnostics.
"""

import argparse
import json
import smtplib
from contextlib import contextmanager
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

try:
    import fcntl
except ImportError:  # pragma: no cover — production and CI are POSIX
    fcntl = None

from app.delivery import ADDRESS_RE, smtp_client, smtp_config
from app.secrets import secret

MAX_SENT_ALERTS = 100


def alert_addresses() -> list[str]:
    """ALERT_EMAIL as a comma-separated list of valid-looking addresses."""
    raw = secret("ALERT_EMAIL") or ""
    return [
        part
        for part in (piece.strip() for piece in raw.split(","))
        if part and ADDRESS_RE.fullmatch(part)
    ]


def read_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def write_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(path)


@contextmanager
def alert_lock(path: Path):
    """Serialize scheduler and healthcheck access to the alert outbox."""
    if fcntl is None:
        yield
        return
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _alert_store(state: dict) -> tuple[dict, dict]:
    alerts = state.get("alerts")
    if not isinstance(alerts, dict):
        alerts = {}
        state["alerts"] = alerts
    pending = alerts.get("pending")
    if not isinstance(pending, dict):
        pending = {}
        alerts["pending"] = pending
    sent = alerts.get("sent")
    if not isinstance(sent, dict):
        sent = {}
        alerts["sent"] = sent
    return pending, sent


def queue_alert(
    path: Path,
    key: str,
    subject: str,
    body: str,
    *,
    now: datetime | None = None,
) -> dict:
    """Persist an alert once. Returns a small status dictionary."""
    if not alert_addresses():
        return {"status": "skipped", "reason": "alert_not_configured"}
    if not key or not subject or not body:
        raise ValueError("alert key, subject and body are required")

    with alert_lock(path):
        state = read_state(path)
        pending, sent = _alert_store(state)
        if key in sent:
            return {"status": "already_sent", "key": key}
        if key in pending:
            return {"status": "already_queued", "key": key}

        moment = now or datetime.now(UTC)
        pending[key] = {
            "subject": subject,
            "body": body,
            "queued_at": moment.isoformat(),
            "attempts": 0,
        }
        write_state(path, state)
        return {"status": "queued", "key": key}


def queue_alert_safely(path: Path, key: str, subject: str, body: str) -> dict:
    """Queueing must never become another pipeline failure mode."""
    try:
        return queue_alert(path, key, subject, body)
    except Exception as error:
        return {"status": "error", "error": type(error).__name__}


def build_alert_message(
    recipients: list[str],
    sender: str,
    key: str,
    subject: str,
    body: str,
    *,
    now: datetime | None = None,
) -> EmailMessage:
    moment = now or datetime.now(UTC)
    digest = sha256(key.encode("utf-8")).hexdigest()[:16]
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message["Date"] = format_datetime(moment)
    message["Message-ID"] = f"<alert-{digest}-{int(moment.timestamp())}@kastle-daily>"
    message["Subject"] = subject
    message.set_content(body.rstrip() + "\n")
    return message


def _error_code(error) -> str:
    code = getattr(error, "smtp_code", None)
    return f"{type(error).__name__}:{code}" if code else type(error).__name__


def transmit_alert(config: dict, factory, message: EmailMessage) -> str | None:
    """Submit one alert. None means accepted; otherwise a sanitized code."""
    client = None
    try:
        client = factory(config)
        client.ehlo_or_helo_if_needed()
        if config["username"]:
            client.login(config["username"], config["password"])
        refused = client.send_message(message)
        return "recipients_refused" if refused else None
    except (
        smtplib.SMTPException,
        TimeoutError,
        ConnectionError,
        OSError,
    ) as error:
        return _error_code(error)
    finally:
        if client is not None:
            try:
                client.close()
            except (smtplib.SMTPException, OSError):
                pass


def _prune_sent(sent: dict) -> None:
    excess = len(sent) - MAX_SENT_ALERTS
    if excess <= 0:
        return
    oldest = sorted(sent, key=lambda key: (str(sent[key]), key))[:excess]
    for key in oldest:
        del sent[key]


def drain_alerts(
    path: Path,
    *,
    config=None,
    factory=smtp_client,
    now: datetime | None = None,
) -> dict:
    """Try every pending alert once. Successful keys leave the queue."""
    with alert_lock(path):
        state = read_state(path)
        pending, sent = _alert_store(state)
        if not pending:
            return {"status": "idle", "pending": 0}

        recipients = alert_addresses()
        if not recipients:
            return {
                "status": "skipped",
                "reason": "alert_not_configured",
                "pending": len(pending),
            }
        config = smtp_config() if config is None else config
        if config is None:
            return {
                "status": "skipped",
                "reason": "smtp_not_configured",
                "pending": len(pending),
            }

        moment = now or datetime.now(UTC)
        sender = config["username"] or "kastle-daily@localhost"
        result = {"attempted": 0, "sent": 0, "failed": 0, "pending": 0}
        for key in list(pending):
            item = pending[key]
            result["attempted"] += 1
            try:
                message = build_alert_message(
                    recipients,
                    sender,
                    key,
                    str(item["subject"]),
                    str(item["body"]),
                    now=moment,
                )
                error = transmit_alert(config, factory, message)
            except Exception as exc:
                error = type(exc).__name__
            item["attempts"] = int(item.get("attempts", 0)) + 1
            if error is None:
                sent[key] = moment.isoformat()
                del pending[key]
                result["sent"] += 1
            else:
                item["last_error"] = error
                result["failed"] += 1

        _prune_sent(sent)
        result["pending"] = len(pending)
        write_state(path, state)
        result["status"] = "sent" if result["sent"] else "failed"
        return result


def drain_alerts_safely(path: Path) -> dict:
    """Alert draining must never take the scheduler loop down."""
    try:
        return drain_alerts(path)
    except Exception as error:
        return {"status": "error", "error": type(error).__name__}


def send_test_alert(*, config=None, factory=smtp_client, now=None) -> dict:
    """Send one undeduplicated configuration test without recipient details."""
    recipients = alert_addresses()
    if not recipients:
        return {"status": "skipped", "reason": "alert_not_configured"}
    config = smtp_config() if config is None else config
    if config is None:
        return {"status": "skipped", "reason": "smtp_not_configured"}

    moment = now or datetime.now(UTC)
    key = f"test:{uuid4()}"
    sender = config["username"] or "kastle-daily@localhost"
    message = build_alert_message(
        recipients,
        sender,
        key,
        "Kastle Daily operations alert test",
        "The Kastle Daily operations alert path is configured correctly.\n\n"
        "This test message does not indicate a production problem.\n",
        now=moment,
    )
    try:
        error = transmit_alert(config, factory, message)
    except Exception as exc:
        error = type(exc).__name__
    if error is not None:
        return {"status": "failed", "error": error}
    return {"status": "sent", "recipients": len(recipients)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--test",
        action="store_true",
        help="send one operations-alert test message, then exit",
    )
    args = parser.parse_args(argv)
    if args.test:
        result = send_test_alert()
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "sent" else 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

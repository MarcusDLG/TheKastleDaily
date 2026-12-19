import json
import smtplib
import threading
from datetime import UTC, datetime

from app.alerts import drain_alerts, queue_alert

NOW = datetime(2026, 11, 25, 12, tzinfo=UTC)
CONFIG = {"host": "smtp.test", "port": 465, "username": "u@test", "password": "p"}
KEY = "edition:2026-11-25"
SUBJECT = "Kastle Daily edition 2026-11-25 needs attention"
BODY = "The Kastle Daily needs attention.\n\nIssue: test"


class FakeSMTP:
    def __init__(self, plan):
        self.plan = plan
        self.messages = []
        self.closed = False

    def ehlo_or_helo_if_needed(self):
        error = self.plan.get("ehlo")
        if error is not None:
            raise error

    def login(self, username, password):
        error = self.plan.get("login")
        if error is not None:
            raise error

    def send_message(self, message):
        error = self.plan.get("send")
        if error is not None:
            raise error
        self.messages.append(message)
        return self.plan.get("refused", {})

    def close(self):
        self.closed = True


def factory_for(plan):
    seen = []

    def factory(config):
        client = FakeSMTP(plan)
        seen.append(client)
        return client

    factory.seen = seen
    return factory


def test_queue_requires_configured_alert_address(tmp_path, monkeypatch):
    monkeypatch.delenv("ALERT_EMAIL", raising=False)
    path = tmp_path / "run-state.json"
    result = queue_alert(path, KEY, SUBJECT, BODY, now=NOW)
    assert result["status"] == "skipped"
    assert result["reason"] == "alert_not_configured"
    assert not path.exists()


def test_queue_alert_dedupes_by_issue_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "run-state.json"
    first = queue_alert(path, KEY, SUBJECT, BODY, now=NOW)
    second = queue_alert(path, KEY, SUBJECT, BODY, now=NOW)

    assert first["status"] == "queued"
    assert second["status"] == "already_queued"
    state = json.loads(path.read_text())
    (item,) = state["alerts"]["pending"].values()
    assert item["subject"] == SUBJECT
    assert item["body"] == BODY
    assert item["attempts"] == 0


def test_drain_sends_plaintext_alert_and_marks_key_sent(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "run-state.json"
    queue_alert(path, KEY, SUBJECT, BODY, now=NOW)
    factory = factory_for({})

    result = drain_alerts(path, config=CONFIG, factory=factory, now=NOW)

    assert result["status"] == "sent"
    assert result["attempted"] == 1
    assert result["sent"] == 1
    assert result["pending"] == 0
    (client,) = factory.seen
    assert client.closed
    (message,) = client.messages
    assert message["To"] == "ops@example.test"
    assert message["From"] == "u@test"
    assert message["Subject"] == SUBJECT
    assert message["Message-ID"].startswith("<alert-")
    assert "Issue: test" in message.get_content()

    state = json.loads(path.read_text())
    assert state["alerts"]["pending"] == {}
    assert KEY in state["alerts"]["sent"]
    assert queue_alert(path, KEY, SUBJECT, BODY)["status"] == "already_sent"

    again = drain_alerts(path, config=CONFIG, factory=factory, now=NOW)
    assert again["status"] == "idle"
    assert len(factory.seen) == 1


def test_failed_send_stays_pending_and_retries(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "run-state.json"
    queue_alert(path, KEY, SUBJECT, BODY, now=NOW)

    broken = factory_for({"send": smtplib.SMTPServerDisconnected("down")})
    failed = drain_alerts(path, config=CONFIG, factory=broken, now=NOW)
    assert failed["status"] == "failed"
    assert failed["sent"] == 0
    assert failed["pending"] == 1

    state = json.loads(path.read_text())
    item = state["alerts"]["pending"][KEY]
    assert item["attempts"] == 1
    assert item["last_error"] == "SMTPServerDisconnected"

    working = factory_for({})
    recovered = drain_alerts(path, config=CONFIG, factory=working, now=NOW)
    assert recovered["sent"] == 1
    assert recovered["pending"] == 0
    assert len(working.seen[0].messages) == 1


def test_partial_recipient_refusal_is_retried(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "run-state.json"
    queue_alert(path, KEY, SUBJECT, BODY, now=NOW)
    refused = {"ops@example.test": (550, b"no")}
    result = drain_alerts(
        path,
        config=CONFIG,
        factory=factory_for({"refused": refused}),
        now=NOW,
    )
    assert result["failed"] == 1
    state = json.loads(path.read_text())
    assert state["alerts"]["pending"][KEY]["last_error"] == "recipients_refused"


def test_missing_smtp_leaves_pending_alerts(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    for variable in ("SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD"):
        monkeypatch.delenv(variable, raising=False)
    path = tmp_path / "run-state.json"
    queue_alert(path, KEY, SUBJECT, BODY, now=NOW)

    result = drain_alerts(path, now=NOW)
    assert result["status"] == "skipped"
    assert result["reason"] == "smtp_not_configured"
    assert result["pending"] == 1
    assert KEY in json.loads(path.read_text())["alerts"]["pending"]


def test_comma_separated_alert_addresses_share_one_message(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "one@example.test, two@example.test")
    path = tmp_path / "run-state.json"
    queue_alert(path, KEY, SUBJECT, BODY, now=NOW)
    factory = factory_for({})

    result = drain_alerts(path, config=CONFIG, factory=factory, now=NOW)
    assert result["sent"] == 1
    message = factory.seen[0].messages[0]
    assert message["To"] == "one@example.test, two@example.test"


def test_sent_history_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "run-state.json"
    state = {
        "alerts": {
            "pending": {
                KEY: {
                    "subject": SUBJECT,
                    "body": BODY,
                    "queued_at": NOW.isoformat(),
                    "attempts": 0,
                }
            },
            "sent": {
                f"old:{index}": f"2026-11-{index + 1:02d}T00:00:00+00:00"
                for index in range(100)
            },
        }
    }
    path.write_text(json.dumps(state))

    result = drain_alerts(path, config=CONFIG, factory=factory_for({}), now=NOW)
    assert result["sent"] == 1
    stored = json.loads(path.read_text())["alerts"]["sent"]
    assert len(stored) == 100
    assert KEY in stored
    assert "old:0" not in stored


def test_test_alert_sends_without_touching_persistent_state(tmp_path, monkeypatch):
    from app.alerts import send_test_alert

    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "run-state.json"
    factory = factory_for({})

    result = send_test_alert(config=CONFIG, factory=factory, now=NOW)
    assert result == {"status": "sent", "recipients": 1}
    message = factory.seen[0].messages[0]
    assert message["Subject"] == "Kastle Daily operations alert test"
    assert "does not indicate a production problem" in message.get_content()
    assert not path.exists()


def test_test_alert_reports_smtp_failure_without_addresses(monkeypatch):
    from app.alerts import send_test_alert

    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    factory = factory_for({"send": smtplib.SMTPServerDisconnected("down")})
    result = send_test_alert(config=CONFIG, factory=factory, now=NOW)
    assert result == {"status": "failed", "error": "SMTPServerDisconnected"}
    assert "ops@example.test" not in str(result)


def test_concurrent_drains_cannot_duplicate_a_send(tmp_path, monkeypatch):
    monkeypatch.setenv("ALERT_EMAIL", "ops@example.test")
    path = tmp_path / "alert-state.json"
    queue_alert(path, KEY, SUBJECT, BODY, now=NOW)
    entered = threading.Event()
    release = threading.Event()
    clients = []

    class BlockingSMTP(FakeSMTP):
        def send_message(self, message):
            entered.set()
            self.messages.append(message)
            release.wait(timeout=5)
            return {}

    def factory(config):
        client = BlockingSMTP({})
        clients.append(client)
        return client

    results = []
    errors = []

    def drain():
        try:
            results.append(
                drain_alerts(path, config=CONFIG, factory=factory, now=NOW)
            )
        except Exception as error:
            errors.append(error)

    first = threading.Thread(target=drain)
    second = threading.Thread(target=drain)
    first.start()
    assert entered.wait(timeout=2)
    second.start()
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert sorted(result["status"] for result in results) == ["idle", "sent"]
    assert sum(len(client.messages) for client in clients) == 1

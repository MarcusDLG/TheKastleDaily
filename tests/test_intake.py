"""Email intake: sender allowlist, link extraction, pin ingestion."""

import imaplib
from email.message import EmailMessage

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.intake import (
    PIN_CATEGORY,
    allowed_senders,
    ensure_intake_source,
    extract_urls,
    poll_intake,
    sender_allowed,
)
from app.models import Article, ArticleSource, Base


@pytest.fixture
def sessions():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield factory
    engine.dispose()


def _env(**overrides):
    env = {
        "SMTP_USERNAME": "sender@gmail.com",
        "SMTP_PASSWORD": "app-password",
        "INTAKE_ALLOWED_SENDERS": "owner@gmail.com, second@gmail.com",
    }
    env.update(overrides)
    return env


def _message(sender, subject, text=None, html=None):
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = subject
    message["To"] = "pressmanpublishings+intake@gmail.com"
    if html is not None:
        message.set_content(text or "")
        message.add_alternative(html, subtype="html")
    else:
        message.set_content(text or "")
    return message.as_bytes()


class FakeIMAP:
    """Minimal imaplib.IMAP4_SSL double driven by scripted messages."""

    instances = []

    def __init__(self, host, port):
        self.messages = []
        self.seen = []
        self.logged_out = False
        FakeIMAP.instances.append(self)

    def login(self, username, password):
        self.credentials = (username, password)

    def select(self, mailbox):
        self.mailbox = mailbox

    def search(self, charset, criterion):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.messages)))]

    def fetch(self, number, spec):
        index = int(number) - 1
        return "OK", [(b"1", self.messages[index])]

    def store(self, number, flags, value):
        self.seen.append(int(number))

    def logout(self):
        self.logged_out = True


def test_sender_allowlist_matches_bare_address_case_insensitively():
    allowed = {"owner@gmail.com"}
    assert sender_allowed("Owner <owner@gmail.com>", allowed)
    assert sender_allowed("OWNER@GMAIL.COM", allowed)
    assert not sender_allowed("other@gmail.com", allowed)
    assert not sender_allowed(None, allowed)
    assert not sender_allowed("owner@gmail.com", set())


def test_allowed_senders_parses_comma_list():
    env = {"INTAKE_ALLOWED_SENDERS": " a@x.com ,b@x.com ,"}
    assert allowed_senders(env) == {"a@x.com", "b@x.com"}
    assert allowed_senders({}) == set()


def test_extract_urls_prefers_html_hrefs_and_dedupes():
    html = '<a href="https://example.com/story">x</a> <a href="mailto:a@b.c">m</a>'
    text = "see https://example.com/story and https://other.net/a."
    urls = extract_urls([text], [html])
    assert urls == ["https://example.com/story", "https://other.net/a"]


def test_extract_urls_caps_per_message():
    text = " ".join(f"https://example.com/{i}" for i in range(30))
    assert len(extract_urls([text], [])) == 10


def test_extract_urls_strips_trailing_punctuation():
    assert extract_urls(["(https://example.com/a)."], []) == ["https://example.com/a"]


def test_disabled_without_configuration(sessions):
    with sessions() as session:
        report = poll_intake(session, env={"SMTP_USERNAME": "", "SMTP_PASSWORD": ""})
    assert report == {"status": "disabled", "pins": 0}


def test_poll_ingests_allowlisted_links_and_rejects_others(sessions):
    FakeIMAP.instances = []
    messages = [
        _message(
            "Owner <owner@gmail.com>",
            "FWD: a great read",
            text="https://example.com/interesting deep link",
        ),
        _message("stranger@evil.example", "hi", text="https://evil.example/x"),
    ]

    def opener(host, port):
        client = FakeIMAP(host, port)
        client.messages = messages
        return client

    with sessions() as session:
        report = poll_intake(session, env=_env(), opener=opener)
        session.commit()

        assert report["status"] == "succeeded"
        assert report["examined"] == 2
        assert report["rejected"] == 1

        # only the clean host+path URL form survives extraction
        urls = list(session.scalars(select(ArticleSource.source_url)))
        assert urls == ["https://example.com/interesting"]
        article = session.scalar(select(Article))
        assert article.title == "a great read"

        source = ensure_intake_source(session)
        assert source.category == PIN_CATEGORY
        assert source.kind == "intake"

    client = FakeIMAP.instances[0]
    # everything examined is marked seen, including rejected mail
    assert sorted(client.seen) == [1, 2]
    assert client.logged_out


def test_poll_fails_closed_on_imap_errors(sessions):
    def opener(host, port):
        raise imaplib.IMAP4.error("nope")

    with sessions() as session:
        report = poll_intake(session, env=_env(), opener=opener)
    assert report["status"] == "failed"
    assert report["pins"] == 0
    assert "imap" in report["error"]


def test_repinning_same_url_is_idempotent(sessions):
    FakeIMAP.instances = []
    payload = _message("owner@gmail.com", "again", text="https://example.com/same")

    def opener(host, port):
        client = FakeIMAP(host, port)
        client.messages = [payload]
        return client

    with sessions() as session:
        first = poll_intake(session, env=_env(), opener=opener)
        session.commit()
    FakeIMAP.instances = []
    with sessions() as session:
        second = poll_intake(session, env=_env(), opener=opener)
        session.commit()
        rows = list(session.scalars(select(ArticleSource)))
    assert first["pins"] == 1
    assert second["pins"] == 1  # parsed again, but stored once
    assert len(rows) == 1

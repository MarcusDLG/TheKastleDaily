"""Pin articles into an edition by mail.

The intake mailbox is the sender account itself, reached over IMAP with
the same credentials delivery uses. Every pipeline pass examines unseen
messages: mail from allowlisted senders contributes the links it carries
as pinned candidates, and everything examined is marked seen so a pass
never reprocesses it. Pinned candidates ride the article/provenance
shape of feed items through a synthetic 'intake' source, so extraction,
drafting and cross-edition dedupe treat them exactly like feed stories.

The poll is strictly best-effort: any failure — missing configuration,
IMAP errors, malformed mail — closes the pass's intake step without
disturbing the rest of the pipeline.
"""

import imaplib
import re
from contextlib import suppress
from dataclasses import dataclass
from email import message_from_bytes
from email.utils import parseaddr
from hashlib import sha256
from html.parser import HTMLParser
from os import environ

from sqlalchemy import select

from app.models import IngestionRun, Source

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
INTAKE_ENDPOINT = "intake://email"
INTAKE_PUBLISHER = "Email intake"
PIN_CATEGORY = "pinned"
MAX_URLS_PER_MESSAGE = 10

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_TRAILING = ".,;:!?)}]>\"'"


@dataclass(frozen=True)
class PinItem:
    external_id: str
    url: str
    title: str
    published_at: None = None
    attributed_to: str = ""


class _HrefParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href", "")
        if href.startswith(("http://", "https://")):
            self.hrefs.append(href)


def _hrefs(html: str) -> list[str]:
    """Link targets in one HTML part; malformed markup yields nothing."""
    parser = _HrefParser()
    try:
        parser.feed(html)
    except Exception:  # malformed markup is best-effort
        return []
    return parser.hrefs


def _clean_url(url: str) -> str:
    return url.rstrip(_TRAILING)


def extract_urls(text_parts: list[str], html_parts: list[str]) -> list[str]:
    """Harvest link URLs from message parts, deduped in first-seen order."""
    urls: list[str] = []
    seen: set[str] = set()

    def offer(candidate: str) -> None:
        url = _clean_url(candidate)
        if url and url not in seen and len(urls) < MAX_URLS_PER_MESSAGE:
            seen.add(url)
            urls.append(url)

    for html in html_parts:
        for href in _hrefs(html):
            offer(href)
    for text in text_parts:
        for match in _URL_RE.finditer(text):
            offer(match.group(0))
    return urls


def sender_allowed(header: str | None, allowed: set[str]) -> bool:
    """The allowlist matches the bare address, case-insensitively."""
    if not header:
        return False
    return parseaddr(header)[1].lower() in allowed


def _decoded_payload(part) -> bytes | None:
    try:
        return part.get_payload(decode=True)
    except Exception:  # malformed MIME part carries nothing usable
        return None


def _payload_parts(message) -> tuple[list[str], list[str]]:
    texts, htmls = [], []
    parts = message.walk() if message.is_multipart() else [message]
    for part in parts:
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html"):
            continue
        payload = _decoded_payload(part)
        if not payload:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            decoded = payload.decode(charset, errors="replace")
        except (LookupError, ValueError):
            decoded = payload.decode("utf-8", errors="replace")
        (texts if kind == "text/plain" else htmls).append(decoded)
    return texts, htmls


def _host(url: str) -> str:
    return re.sub(r"^https?://", "", url).split("/")[0].removeprefix("www.")


def _subject_title(message, url: str) -> str:
    subject = (message.get("Subject") or "").strip()
    subject = re.sub(r"^(re|fwd?|aw)\s*:\s*", "", subject, flags=re.IGNORECASE).strip()
    if subject:
        return subject[:200]
    return f"Pinned link from {_host(url)}"


def ensure_intake_source(session) -> Source:
    source = session.scalar(select(Source).where(Source.endpoint == INTAKE_ENDPOINT))
    if source is None:
        source = Source(
            kind="intake",
            endpoint=INTAKE_ENDPOINT,
            publisher=INTAKE_PUBLISHER,
            category=PIN_CATEGORY,
            licensing_note="owner-pinned links",
            approval="approved",
        )
        session.add(source)
        session.flush()
    return source


def allowed_senders(env=environ) -> set[str]:
    raw = env.get("INTAKE_ALLOWED_SENDERS", "")
    return {entry.strip().lower() for entry in raw.split(",") if entry.strip()}


def poll_intake(session, *, env=environ, opener=imaplib.IMAP4_SSL) -> dict:
    """Process unseen intake mail into pinned candidates.

    Returns a report dict; the 'disabled' and 'failed' statuses are
    routine outcomes, never exceptions — intake must not disturb the pass.
    """
    allowed = allowed_senders(env)
    username = env.get("SMTP_USERNAME", "")
    password = env.get("SMTP_PASSWORD", "")
    if not allowed or not username or not password:
        return {"status": "disabled", "pins": 0}

    source = ensure_intake_source(session)
    run = IngestionRun(source_id=source.id)
    session.add(run)
    session.flush()

    items = []
    examined = rejected = 0
    try:
        client = opener(IMAP_HOST, IMAP_PORT)
        try:
            client.login(username, password)
            client.select("INBOX")
            _, data = client.search(None, "UNSEEN")
            for number in data[0].split():
                _, fetched = client.fetch(number, "(RFC822)")
                if not fetched or not isinstance(fetched[0], tuple):
                    continue
                examined += 1
                message = message_from_bytes(fetched[0][1])
                client.store(number, "+FLAGS", "\\Seen")
                if not sender_allowed(message.get("From"), allowed):
                    rejected += 1
                    continue
                texts, htmls = _payload_parts(message)
                for url in extract_urls(texts, htmls):
                    items.append(
                        PinItem(
                            external_id=sha256(url.encode()).hexdigest(),
                            url=url,
                            title=_subject_title(message, url),
                            published_at=None,
                            attributed_to=_host(url),
                        )
                    )
        finally:
            with suppress(Exception):
                client.logout()
    except Exception as error:  # IMAP is untrusted network surface
        run.status = "failed"
        run.error_code = f"imap_{type(error).__name__}"[:200]
        return {"status": "failed", "error": run.error_code, "pins": 0}

    from app.ingest import _store_items

    _store_items(session, source, run, items)
    run.status = "succeeded"
    return {
        "status": "succeeded",
        "pins": len(items),
        "examined": examined,
        "rejected": rejected,
    }


def poll_intake_safely(sessions) -> dict:
    """Session-scoped wrapper for the pipeline pass; never raises."""
    try:
        with sessions() as session:
            report = poll_intake(session)
            session.commit()
            return report
    except Exception as error:  # intake is best-effort by design
        return {"status": "failed", "error": type(error).__name__, "pins": 0}

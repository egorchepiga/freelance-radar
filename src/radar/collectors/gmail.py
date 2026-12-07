"""Platform alert e-mails from Gmail over IMAP.

Read-only by construction: folders are opened with EXAMINE (``readonly=True``),
bodies are fetched with ``BODY.PEEK[]`` so nothing is marked as read, and no
command that changes the mailbox (STORE, COPY, MOVE, EXPUNGE, APPEND) is ever
issued. Links inside the e-mails are never followed: LinkedIn and Upwork postings
reach the digest only as the links their own alerts contain.

Alert e-mails carry per-recipient data (login tokens in links, the recipient's
name in the footer). Before anything is stored, footers are cut, query strings
are removed from every URL and the local part of every e-mail address is masked.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import imaplib
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.utils import parseaddr
from pathlib import Path
from typing import Protocol

from radar.collectors.base import Collector
from radar.config import GmailSource
from radar.http import FetchError
from radar.models import RawLead
from radar.text import html_to_text, parse_datetime

log = logging.getLogger(__name__)

FETCH_BATCH = 50
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class Mailbox(Protocol):
    def messages(self, since: datetime) -> list[bytes]: ...


ImapConnect = Callable[[str, int, float], imaplib.IMAP4]


def _ssl_connect(host: str, port: int, timeout: float) -> imaplib.IMAP4:
    return imaplib.IMAP4_SSL(host, port, timeout=timeout)


def imap_date(dt: datetime) -> str:
    """IMAP date (RFC 3501 ``date``), independent of the process locale."""
    return f"{dt.day:02d}-{_MONTHS[dt.month - 1]}-{dt.year}"


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


_LIST_LINE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>"(?:[^"\\]|\\.)*"|\S+)\s*$'
)


class ImapMailbox:
    """Reads the lead label and alert senders from Gmail. Never changes the mailbox."""

    def __init__(self, cfg: GmailSource, *, connect: ImapConnect = _ssl_connect) -> None:
        self._cfg = cfg
        self._connect = connect

    def messages(self, since: datetime) -> list[bytes]:
        cfg = self._cfg
        if not cfg.user or cfg.password is None:
            raise FetchError("RADAR_IMAP_USER and RADAR_IMAP_PASSWORD must be set")
        try:
            conn = self._connect(cfg.host, cfg.port, cfg.timeout_s)
        except (OSError, imaplib.IMAP4.error) as exc:
            raise FetchError(
                f"IMAP connection to {cfg.host} failed: {type(exc).__name__}"
            ) from None
        try:
            try:
                conn.login(cfg.user, cfg.password.get_secret_value())
            except imaplib.IMAP4.error:
                # The server's text may echo the user name; keep it out of logs.
                raise FetchError("IMAP login failed (Gmail needs an app password)") from None
            found: dict[str, bytes] = {}
            if cfg.label:
                self._collect(conn, _quote(cfg.label), ["SINCE", imap_date(since)], found)
            if cfg.senders:
                after = (since - timedelta(days=1)).strftime("%Y/%m/%d")
                query = f"from:({' OR '.join(cfg.senders)}) after:{after}"
                self._collect(conn, self._all_mail(conn), ["X-GM-RAW", _quote(query)], found)
            return list(found.values())
        except (OSError, imaplib.IMAP4.error) as exc:
            raise FetchError(f"IMAP error: {type(exc).__name__}") from None
        finally:
            with suppress(Exception):
                conn.logout()

    def _all_mail(self, conn: imaplib.IMAP4) -> str:
        """The ``\\All`` folder; its name depends on the account language."""
        typ, data = conn.list()
        if typ == "OK":
            for line in data:
                if not isinstance(line, bytes):
                    continue
                m = _LIST_LINE.match(line)
                if m and b"\\all" in m.group("flags").lower():
                    return m.group("name").decode("ascii", errors="replace")
        return _quote("[Gmail]/All Mail")

    def _collect(
        self, conn: imaplib.IMAP4, folder: str, criteria: list[str], found: dict[str, bytes]
    ) -> None:
        typ, _ = conn.select(folder, readonly=True)
        if typ != "OK":
            log.warning("gmail: folder %s not found, skipped", folder)
            return
        typ, data = conn.uid("SEARCH", *criteria)
        if typ != "OK":
            raise FetchError(f"IMAP search failed in {folder}")
        uids = data[0].split() if data and data[0] else []
        uids = uids[-self._cfg.max_messages :]
        for start in range(0, len(uids), FETCH_BATCH):
            batch = b",".join(uids[start : start + FETCH_BATCH]).decode("ascii")
            typ, items = conn.uid("FETCH", batch, "(BODY.PEEK[])")
            if typ != "OK":
                raise FetchError(f"IMAP fetch failed in {folder}")
            for item in items:
                if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes):
                    found.setdefault(_message_key(item[1]), item[1])


def _message_key(raw: bytes) -> str:
    headers = BytesHeaderParser().parsebytes(raw)
    message_id = str(headers.get("Message-ID") or "").strip()
    return message_id or hashlib.sha256(raw).hexdigest()


class FixtureMailbox:
    """Serves saved ``*.eml`` files. Used by tests and ``--fixtures``."""

    def __init__(self, directory: Path) -> None:
        self._dir = directory

    def messages(self, since: datetime) -> list[bytes]:
        if not self._dir.is_dir():
            raise FetchError(f"fixture directory {self._dir.name} missing")
        return [p.read_bytes() for p in sorted(self._dir.glob("*.eml"))]


# --- parsing -----------------------------------------------------------------


@dataclass(frozen=True)
class Platform:
    """An alert sender whose e-mails list jobs as links that identify them."""

    name: str
    domains: tuple[str, ...]
    job_link: re.Pattern[str]
    canonical: str


PLATFORMS: tuple[Platform, ...] = (
    Platform(
        "linkedin",
        ("linkedin.com",),
        re.compile(r"https?://(?:[\w-]+\.)?linkedin\.com/(?:comm/)?jobs/view/(?P<id>\d+)", re.I),
        "https://www.linkedin.com/jobs/view/{id}",
    ),
    Platform(
        "upwork",
        ("upwork.com",),
        re.compile(
            r"https?://(?:[\w-]+\.)?upwork\.com/(?:jobs|freelance-jobs/apply)/"
            r"(?:[^\s?#~]*_)?(?P<id>~[0-9a-z]{8,})",
            re.I,
        ),
        "https://www.upwork.com/jobs/{id}",
    ),
)

_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@(?P<domain>(?:[\w-]+\.)+[a-zа-я]{2,})", re.I)
_FOOTER = re.compile(
    r"^[ \t]*(?:This (?:e-?mail|message) was (?:intended|sent) (?:for|to)|You(?:'re| are) receiving"
    r"|Unsubscribe|Manage (?:your )?(?:job )?alerts|Это сообщение эл\. почты адресовано"
    r"|Вы получаете|Отменить подписку|Управлять рекомендациями|©)",
    re.I | re.M,
)
_SEPARATOR = re.compile(r"^[-–—_=*]{6,}$")
_LINK_LABEL = re.compile(
    r"^(?:View (?:the )?job|See (?:the )?job|Apply now|View details|См\. вакансию"
    r"|Смотреть вакансию)\s*:?\s*",
    re.I,
)
_SUBJECT_PREFIX = re.compile(r"^\s*(?:(?:fwd?|fw|re|aw|wg)\s*:\s*)+", re.I)
_ANCHOR = re.compile(
    r"<a\b[^>]*?href=[\"'](?P<href>[^\"']+)[\"'][^>]*>(?P<label>.*?)</a>", re.I | re.S
)
_BLANKS = re.compile(r"\n{3,}")


def strip_url(url: str) -> str:
    """Scheme, host and path only: alert links carry per-recipient tokens."""
    m = re.match(r"(?P<base>https?://[^/?#\s]+[^?#\s]*)", url)
    return m.group("base").rstrip("/") if m else url


def scrub(text: str) -> str:
    """Cut the footer, drop query strings, mask the local part of e-mail addresses."""
    if m := _FOOTER.search(text):
        text = text[: m.start()]
    text = _URL.sub(lambda u: strip_url(u.group(0)), text)
    text = _EMAIL.sub(lambda e: f"…@{e.group('domain')}", text)
    return _BLANKS.sub("\n\n", text).strip()


def _bodies(msg: EmailMessage) -> tuple[str, str]:
    """(text/plain, text/html) of a message, empty strings when absent."""
    plain = html = ""
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            continue
        if not isinstance(content, str):
            continue
        if ctype == "text/plain" and not plain:
            plain = content
        elif ctype == "text/html" and not html:
            html = content
    return plain, html


def _html_text(html: str) -> str:
    """HTML to text, keeping each link's target next to its label."""
    return html_to_text(_ANCHOR.sub(lambda a: f"{a.group('label')} {a.group('href')}", html))


@dataclass(frozen=True)
class Card:
    url: str
    lines: tuple[str, ...]


_ALERT_PREFIX = re.compile(
    r"^\s*(?:new job|job alert|new project|new mission|новая вакансия|новый проект)\s*:\s*", re.I
)
# Marketplaces where every job is remote by definition.
_REMOTE_PLATFORMS = frozenset({"upwork"})
_VERIFIED = re.compile(r"\bpayment (?:method )?verified\b", re.I)


def _card_like(card: Card) -> bool:
    """Title / company / location lines, as in digest alerts, not a wrapped paragraph."""
    lines = card.lines
    wrapped = any(nxt[:1].islower() for nxt in lines[1:])
    return 1 <= len(lines) <= 5 and all(len(line) <= 120 for line in lines) and not wrapped


_JOB_PATH = re.compile(r"/(?:vacanc|jobs?\b|projects?\b|missions?\b|gigs?\b|positions?\b)", re.I)


def _job_link(text: str, sender: str) -> str | None:
    """First link to a posting on the sender's own site, query string removed."""
    domain = sender.lower().rpartition("@")[2]
    base = ".".join(domain.split(".")[-2:])
    for m in _URL.finditer(text):
        url = strip_url(m.group(0))
        host = url.split("/")[2].lower() if url.count("/") >= 2 else ""
        if base and (host == base or host.endswith("." + base)) and _JOB_PATH.search(url):
            return url
    return None


def find_cards(text: str, platform: Platform) -> list[Card]:
    """Jobs in an alert: the block of non-blank lines that ends with the job's link."""
    cards: dict[str, Card] = {}
    block: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or _SEPARATOR.match(line):
            block = []
            continue
        m = platform.job_link.search(line)
        if m is None:
            block.append(line)
            continue
        url = platform.canonical.format(id=m.group("id"))
        label = _LINK_LABEL.sub("", _URL.sub("", line)).strip(" :")
        lines = [x for x in block if not _URL.fullmatch(x)]
        if label and not lines:
            lines = [label]  # "<title> <link>" on one line, as HTML anchors become
        if lines and url not in cards:
            cards[url] = Card(url, tuple(lines))
        block = []
    return list(cards.values())


def _sender_name(address: str, senders: list[str]) -> str | None:
    """Short platform name if the address matches a configured alert sender."""
    address = address.lower()
    domain = address.rpartition("@")[2]
    for sender in senders:
        s = sender.lower().lstrip("@")
        if address == s or domain == s or domain.endswith("." + s) or s in domain:
            host = s.rpartition("@")[2]
            labels = host.split(".")
            return labels[-2] if len(labels) >= 2 else labels[0]
    return None


class GmailCollector(Collector):
    type = "gmail"

    def __init__(self, cfg: GmailSource, mailbox: Mailbox) -> None:
        super().__init__(cfg.name, _NoFetch())
        self._cfg = cfg
        self._mailbox = mailbox

    @property
    def url(self) -> str:
        return f"imaps://{self._cfg.host}"

    def collect(self, since: datetime) -> list[RawLead]:
        leads = [lead for raw in self._mailbox.messages(since) for lead in self.parse(raw)]
        return [lead for lead in leads if lead.posted_at is None or lead.posted_at >= since]

    def parse(self, payload: bytes) -> list[RawLead]:
        msg = email.message_from_bytes(payload, policy=email.policy.default)
        posted = parse_datetime(str(msg.get("Date") or ""))
        sender = parseaddr(str(msg.get("From") or ""))[1]
        subject = _SUBJECT_PREFIX.sub("", str(msg.get("Subject") or "")).strip()
        plain, html = _bodies(msg)
        texts = [t for t in (plain, _html_text(html) if html else "") if t]

        for platform in PLATFORMS:
            for text in texts:
                if cards := find_cards(text, platform):
                    if len(cards) == 1 and not _card_like(cards[0]):
                        # One job per e-mail: the subject is the title, the body the text.
                        return [self._single_lead(cards[0], platform.name, subject, text, posted)]
                    return [self._card_lead(card, platform.name, posted) for card in cards]

        sender_domain = sender.lower().rpartition("@")[2]
        if any(sender_domain.endswith(d) for p in PLATFORMS for d in p.domains):
            return []  # a LinkedIn/Upwork e-mail without job links is not an alert
        body = scrub(texts[0]) if texts else ""
        if not subject or not body:
            return []
        origin = _sender_name(sender, self._cfg.senders)
        return [
            RawLead(
                source=f"{self.name}:{origin or 'forwarded'}",
                title=scrub(_ALERT_PREFIX.sub("", subject))[:200],
                # A forwarded lead links to whatever the sender pasted; only alert
                # e-mails get a canonical posting link.
                url=_job_link(texts[0], sender) if origin else None,
                posted_at=posted,
                text=body,
                tags=(origin or "forwarded",),
                verified=bool(_VERIFIED.search(body)),
            )
        ]

    def _single_lead(
        self, card: Card, platform: str, subject: str, text: str, posted: datetime | None
    ) -> RawLead:
        body = scrub(text)
        return RawLead(
            source=f"{self.name}:{platform}",
            title=scrub(_ALERT_PREFIX.sub("", subject))[:200] or card.lines[0][:200],
            url=card.url,
            posted_at=posted,
            text=body,
            tags=(platform,),
            remote_hint=True if platform in _REMOTE_PLATFORMS else None,
            verified=bool(_VERIFIED.search(body)),
        )

    def _card_lead(self, card: Card, platform: str, posted: datetime | None) -> RawLead:
        lines = [scrub(line) for line in card.lines]
        title, company, location = [*lines, "", "", ""][:3]
        return RawLead(
            source=f"{self.name}:{platform}",
            title=title[:200],
            company=company or None,
            url=card.url,
            posted_at=posted,
            text="\n".join(lines),
            location=location or None,
            tags=(platform,),
            remote_hint=True if platform in _REMOTE_PLATFORMS else None,
        )


class _NoFetch:
    def get_bytes(self, url: str) -> bytes:
        raise FetchError("the Gmail collector reads a mailbox, not a URL")

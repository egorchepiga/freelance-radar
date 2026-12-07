"""Gmail collector: alert parsing on saved .eml files and a read-only IMAP session."""

from __future__ import annotations

import builtins
import imaplib
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr

from radar.collectors.gmail import (
    FixtureMailbox,
    GmailCollector,
    ImapMailbox,
    imap_date,
    scrub,
    strip_url,
)
from radar.config import GmailSource, load_config
from radar.http import FetchError

FIXTURES = Path(__file__).parent / "fixtures" / "gmail"
SENDERS = ["jobs-noreply@linkedin.com", "upwork.com", "habr.com"]
SINCE = datetime(2026, 11, 30, tzinfo=UTC)


def _cfg(**kw: Any) -> GmailSource:
    data: dict[str, Any] = {"name": "gmail", "type": "gmail", "senders": SENDERS} | kw
    return GmailSource.model_validate(data)


def _collector(**kw: Any) -> GmailCollector:
    return GmailCollector(_cfg(**kw), FixtureMailbox(FIXTURES))


def _by_title() -> dict[str, Any]:
    return {lead.title: lead for lead in _collector().collect(SINCE)}


# --- parsing --------------------------------------------------------------------------


def test_fixture_leads_and_sources() -> None:
    leads = _by_title()
    assert set(leads) == {
        "Freelance DevOps Engineer (K3S, Rancher)",
        "Senior Platform Engineer",
        "Kubernetes Consultant",
        "HAProxy to Kubernetes ingress migration",
        "Retainer: on-prem Kubernetes support, 8-10 h/week",
        "DevOps-инженер (удалённо)",
    }
    sources = {lead.source for lead in leads.values()}
    assert sources == {"gmail:linkedin", "gmail:upwork", "gmail:forwarded", "gmail:habr"}


def test_linkedin_digest_is_split_into_cards() -> None:
    lead = _by_title()["Freelance DevOps Engineer (K3S, Rancher)"]
    assert lead.company == "Harbor Line Logistics"
    assert lead.location == "European Union (Remote)"
    assert lead.url == "https://www.linkedin.com/jobs/view/4100000001"
    assert "15-20 hours per week" in lead.text
    assert lead.posted_at == datetime(2026, 12, 7, 6, 12, tzinfo=UTC)


def test_single_job_alert_uses_subject_and_body() -> None:
    lead = _by_title()["HAProxy to Kubernetes ingress migration"]
    assert lead.url == "https://www.upwork.com/jobs/~01a1b2c3d4e5f6a7b8"
    assert lead.verified is True
    assert "$55.00-$80.00" in lead.text and "runbook" in lead.text


def test_forwarded_lead_has_no_link_and_masked_addresses() -> None:
    lead = _by_title()["Retainer: on-prem Kubernetes support, 8-10 h/week"]
    assert lead.url is None
    assert "…@fjordbyte.example" in lead.text
    assert "dana.client@" not in lead.text and "sam.example@" not in lead.text


def test_generic_alert_links_to_the_posting_without_tracking() -> None:
    lead = _by_title()["DevOps-инженер (удалённо)"]
    assert lead.url == "https://career.habr.com/vacancies/1000000001"
    assert "₽" in lead.text and "Вы получаете" not in lead.text


def test_nothing_personal_or_secret_survives() -> None:
    for lead in _collector().collect(SINCE):
        blob = " ".join(
            str(v) for v in (lead.title, lead.company, lead.location, lead.url, lead.text)
        )
        for needle in ("FAKE", "otpToken", "trackingId", "Test User", "test.user", "utm_"):
            assert needle not in blob, (needle, lead.title)


def test_since_cuts_old_messages() -> None:
    leads = _collector().collect(datetime(2026, 12, 6, tzinfo=UTC))
    assert {lead.source for lead in leads} == {"gmail:linkedin", "gmail:upwork", "gmail:habr"}


def _message(sender: str, subject: str, body: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = subject
    msg["Date"] = "Mon, 07 Dec 2026 06:00:00 +0000"
    msg.set_content(body)
    return msg.as_bytes()


def test_platform_mail_without_job_links_is_ignored() -> None:
    raw = _message(
        "LinkedIn <messages-noreply@linkedin.com>",
        "Your application was viewed",
        "Someone viewed your application.\nhttps://www.linkedin.com/feed/",
    )
    assert _collector().parse(raw) == []


def test_forwarded_linkedin_alert_is_still_parsed_as_cards() -> None:
    body = (
        "fyi\n\nPlatform Engineer\nExample GmbH\nRemote\n"
        "View job: https://www.linkedin.com/jobs/view/4199999999/?trk=x\n\n"
        "-----------\n\nSRE\nOther AG\nRemote\n"
        "View job: https://www.linkedin.com/comm/jobs/view/4199999998\n"
    )
    leads = _collector().parse(_message("friend@example.org", "Fwd: jobs", body))
    assert [lead.title for lead in leads] == ["Platform Engineer", "SRE"]
    assert {lead.source for lead in leads} == {"gmail:linkedin"}


def test_message_without_body_or_subject_is_skipped() -> None:
    assert _collector().parse(_message("x@example.org", "", "text")) == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/jobs/1?token=abc#x", "https://example.com/jobs/1"),
        ("https://example.com/", "https://example.com"),
        ("http://example.com/a/b/?q=1", "http://example.com/a/b"),
    ],
)
def test_strip_url(url: str, expected: str) -> None:
    assert strip_url(url) == expected


def test_scrub_cuts_footer_and_masks() -> None:
    text = "Job text, mail hr@corp.example\nhttps://x.example/j/1?id=7\n\nUnsubscribe: ..."
    assert scrub(text) == "Job text, mail …@corp.example\nhttps://x.example/j/1"


def test_imap_date_is_locale_free() -> None:
    assert imap_date(datetime(2026, 3, 5, tzinfo=UTC)) == "05-Mar-2026"


# --- IMAP session ---------------------------------------------------------------------


def _raw(i: int, message_id: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Upwork <donotreply@upwork.com>"
    msg["Subject"] = f"New job: Kubernetes help {i}"
    msg["Date"] = "Mon, 07 Dec 2026 06:00:00 +0000"
    msg["Message-ID"] = message_id
    msg.set_content(f"Need help.\nView job: https://www.upwork.com/jobs/~01000000000000000{i}")
    return msg.as_bytes()


class FakeImap:
    """Records every command; answers like Gmail with a localized All Mail folder."""

    ALL_MAIL = '"[Gmail]/&BBIEQQRP- &BD8EPgRHBEIEMA-"'

    def __init__(self, *, fail_login: bool = False) -> None:
        self.fail_login = fail_login
        self.calls: builtins.list[tuple[Any, ...]] = []
        self.selected = ""
        shared = _raw(1, "<same@example.invalid>")
        self.folders = {
            '"Freelance/Leads"': [shared, _raw(2, "<two@example.invalid>")],
            self.ALL_MAIL: [shared, _raw(3, "<three@example.invalid>")],
        }

    def login(self, user: str, password: str) -> tuple[str, builtins.list[bytes]]:
        self.calls.append(("LOGIN", user))
        if self.fail_login:
            raise imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] Invalid credentials {user}")
        return "OK", [b"logged in"]

    def list(self) -> tuple[str, builtins.list[bytes]]:
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren) "/" "Freelance/Leads"',
            b'(\\All \\HasNoChildren) "/" ' + self.ALL_MAIL.encode(),
        ]

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, builtins.list[bytes]]:
        self.calls.append(("SELECT", mailbox, readonly))
        if mailbox not in self.folders:
            return "NO", [b"Unknown mailbox"]
        self.selected = mailbox
        return "OK", [str(len(self.folders[mailbox])).encode()]

    def uid(self, command: str, *args: str) -> tuple[str, builtins.list[Any]]:
        self.calls.append(("UID", command, *args))
        messages = self.folders[self.selected]
        if command == "SEARCH":
            return "OK", [" ".join(str(i + 1) for i in range(len(messages))).encode()]
        assert command == "FETCH"
        items: builtins.list[Any] = []
        for uid in args[0].split(","):
            body = messages[int(uid) - 1]
            items += [(f"{uid} (UID {uid} BODY[] {{{len(body)}}}".encode(), body), b")"]
        return "OK", items

    def logout(self) -> tuple[str, builtins.list[bytes]]:
        self.calls.append(("LOGOUT",))
        return "BYE", [b""]


def _mailbox(fake: FakeImap, **kw: Any) -> ImapMailbox:
    cfg = _cfg(user="someone@example.com", password=SecretStr("app-password-x"), **kw)
    return ImapMailbox(cfg, connect=lambda host, port, timeout: cast(imaplib.IMAP4, fake))


def test_imap_session_is_read_only_and_deduplicated() -> None:
    fake = FakeImap()
    raws = _mailbox(fake).messages(SINCE)
    assert len(raws) == 3  # the shared message is fetched from both folders, kept once

    selects = [c for c in fake.calls if c[0] == "SELECT"]
    assert selects == [("SELECT", '"Freelance/Leads"', True), ("SELECT", FakeImap.ALL_MAIL, True)]
    commands = {c[1] for c in fake.calls if c[0] == "UID"}
    assert commands == {"SEARCH", "FETCH"}
    fetches = [c for c in fake.calls if c[:2] == ("UID", "FETCH")]
    assert all(c[3] == "(BODY.PEEK[])" for c in fetches)
    assert fake.calls[-1] == ("LOGOUT",)

    searches = [c[2:] for c in fake.calls if c[:2] == ("UID", "SEARCH")]
    assert searches[0] == ("SINCE", "30-Nov-2026")
    assert searches[1][0] == "X-GM-RAW"
    assert searches[1][1] == (
        '"from:(jobs-noreply@linkedin.com OR upwork.com OR habr.com) after:2026/11/29"'
    )


def test_imap_respects_max_messages_newest_first() -> None:
    fake = FakeImap()
    raws = _mailbox(fake, max_messages=1, senders=[]).messages(SINCE)
    assert len(raws) == 1 and b"Kubernetes help 2" in raws[0]


def test_missing_label_is_skipped() -> None:
    fake = FakeImap()
    raws = _mailbox(fake, label="No/Such", senders=[]).messages(SINCE)
    assert raws == []


def test_login_failure_hides_credentials() -> None:
    with pytest.raises(FetchError) as info:
        _mailbox(FakeImap(fail_login=True)).messages(SINCE)
    assert "app password" in str(info.value)
    assert "someone@example.com" not in str(info.value)
    assert "app-password-x" not in str(info.value)


def test_missing_credentials() -> None:
    with pytest.raises(FetchError, match="RADAR_IMAP_USER"):
        ImapMailbox(_cfg()).messages(SINCE)


def test_connection_error_is_a_fetch_error() -> None:
    def refuse(host: str, port: int, timeout: float) -> imaplib.IMAP4:
        raise ConnectionRefusedError("nope")

    cfg = _cfg(user="u@example.com", password=SecretStr("p"))
    with pytest.raises(FetchError, match="ConnectionRefusedError"):
        ImapMailbox(cfg, connect=refuse).messages(SINCE)


def test_imap_credentials_come_from_environment(tmp_path: Path) -> None:
    config = tmp_path / "c.yaml"
    config.write_text("sources:\n  - {name: gmail, type: gmail}\n", encoding="utf-8")
    cfg = load_config(
        config, env={"RADAR_IMAP_USER": "u@example.com", "RADAR_IMAP_PASSWORD": "secret"}
    )
    source = cfg.sources[0]
    assert isinstance(source, GmailSource)
    assert source.user == "u@example.com"
    assert source.password is not None and source.password.get_secret_value() == "secret"
    assert "secret" not in repr(source)


def test_fixture_mailbox_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(FetchError):
        FixtureMailbox(tmp_path / "none").messages(SINCE)

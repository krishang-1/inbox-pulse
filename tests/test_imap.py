import imaplib
from datetime import datetime, timedelta, timezone

import pytest

from inbox_pulse.mail import imap
from inbox_pulse.mail.parse import parse_message
from tests.conftest import FIXTURES

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def idate(dt: datetime) -> str:
    return f"{dt.day:02d}-{imap._MONTHS[dt.month - 1]}-{dt.year} {dt:%H:%M:%S} +0000"


class FakeIMAP:
    """Mimics imaplib.IMAP4 responses. Has no store/expunge/copy, so any write would crash."""

    def __init__(self, messages, gmail=True, reject_after=False, reject_raw=False, labels_after_literal=False):
        # messages: list of (uid, fixture_name, received, labels)
        self.messages = {str(u): (FIXTURES.joinpath(n).read_bytes(), r, l) for u, n, r, l in messages}
        self.gmail = gmail
        self.reject_after = reject_after
        self.reject_raw = reject_raw
        self.labels_after_literal = labels_after_literal
        self.capabilities = ("IMAP4REV1",)
        self.commands = []
        self.selected_readonly = None

    def login(self, user, password):
        if password != "pw":
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED secret detail")
        return "OK", [b"ok"]

    def capability(self):
        caps = b"IMAP4rev1 X-GM-EXT-1 IDLE" if self.gmail else b"IMAP4rev1 IDLE"
        return "OK", [caps]

    def select(self, mailbox="INBOX", readonly=False):
        self.selected_readonly = readonly
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, command, *args):
        self.commands.append((command, args))
        if command == "SEARCH":
            if args[0] == "X-GM-RAW":
                if not self.gmail:
                    return "BAD", [b"unknown"]
                if "after:" in args[1] and self.reject_after:
                    raise imaplib.IMAP4.error("bad search")
                if self.reject_raw:
                    return "NO", [b"nope"]
            return "OK", [" ".join(self.messages).encode()]
        if command == "FETCH":
            uids, items = args
            assert "PEEK" in items, "bodies must be fetched with BODY.PEEK"
            out = []
            for u in uids.split(","):
                raw, received, labels = self.messages[u]
                if "HEADER.FIELDS" in items:
                    head = raw.split(b"\n\n", 1)[0] + b"\n\n"
                    lit, sect = head, b"BODY[HEADER.FIELDS (MESSAGE-ID DATE FROM SUBJECT)]"
                else:
                    lit, sect = raw, b"BODY[]<0>"
                lab = b""
                if "X-GM-LABELS" in items:
                    lab = b" X-GM-LABELS (" + b" ".join(b'"' + x.replace("\\", "\\\\").encode() + b'"' for x in labels) + b")"
                date = b' INTERNALDATE "' + idate(received).encode() + b'"'
                if self.labels_after_literal:
                    out.append((b"1 (UID " + u.encode() + date + b" " + sect + b" {%d}" % len(lit), lit))
                    out.append(lab + b")")
                else:
                    out.append((b"1 (UID " + u.encode() + date + lab + b" " + sect + b" {%d}" % len(lit), lit))
                    out.append(b")")
            return "OK", out
        raise AssertionError(f"unexpected command {command}")

    def logout(self):
        return "BYE", []


def run(conn, seen=(), max_emails=40, lookback=24, password="pw"):
    return imap.fetch_new_mail(
        host="imap.example.com", port=993, user="me", password=password,
        lookback_hours=lookback, max_emails=max_emails, is_seen=lambda k: k in seen,
        now=NOW, connect=lambda h, p: conn,
    )


RECENT = NOW - timedelta(hours=2)
MSGS = [
    (101, "base64.eml", RECENT, ["\\Inbox", "\\Important"]),
    (102, "quoted_printable.eml", RECENT, ["\\Inbox"]),
    (103, "html_only.eml", NOW - timedelta(hours=30), ["\\Inbox"]),  # outside 24h window
]


def test_gmail_path_after_and_readonly():
    conn = FakeIMAP(MSGS)
    res = run(conn)
    assert res.path == "gmail-raw-after"
    assert conn.selected_readonly is True
    search = conn.commands[0]
    assert search[0] == "SEARCH" and search[1][0] == "X-GM-RAW"
    assert f"after:{int((NOW - timedelta(hours=24)).timestamp())}" in search[1][1]
    assert "-category:promotions" in search[1][1]
    assert [e.uid for e in res.emails] == ["102", "101"]  # newest first; 103 filtered client-side
    assert res.candidates == 2
    by_uid = {e.uid: e for e in res.emails}
    assert by_uid["101"].gmail_important and not by_uid["102"].gmail_important
    assert "interview is confirmed" in by_uid["101"].body


def test_gmail_falls_back_to_since_then_generic():
    conn = FakeIMAP(MSGS, reject_after=True)
    assert run(conn).path == "gmail-raw-since"
    conn = FakeIMAP(MSGS, reject_after=True, reject_raw=True)
    assert run(conn).path == "generic"


def test_generic_server():
    conn = FakeIMAP(MSGS, gmail=False)
    res = run(conn)
    assert res.path == "generic"
    assert conn.commands[0] == ("SEARCH", ("UNSEEN", "SINCE", "23-Dec-2026"))
    assert all(not e.gmail_important for e in res.emails)


def test_seen_are_skipped_before_body_fetch():
    key = parse_message(FIXTURES.joinpath("base64.eml").read_bytes()).key
    conn = FakeIMAP(MSGS)
    res = run(conn, seen={key})
    assert [e.uid for e in res.emails] == ["102"] and res.skipped_seen == 1
    body_fetch = [c for c in conn.commands if c[0] == "FETCH" and "HEADER" not in c[1][1]]
    assert body_fetch[0][1][0] == "102"


def test_max_emails_defers_rest():
    res = run(FakeIMAP(MSGS), max_emails=1)
    assert [e.uid for e in res.emails] == ["102"] and res.deferred == 1


def test_labels_after_literal():
    res = run(FakeIMAP(MSGS, labels_after_literal=True))
    assert {e.uid: e.gmail_important for e in res.emails} == {"101": True, "102": False}


def test_login_failure_message_is_safe():
    with pytest.raises(imap.ImapError) as info:
        run(FakeIMAP(MSGS), password="wrong")
    assert "secret detail" not in str(info.value)


def test_internaldate_parse():
    assert imap.parse_internaldate(b" 5-Dec-2026 09:08:07 +0530") == datetime(
        2026, 12, 5, 9, 8, 7, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )
    assert imap.parse_internaldate(b"garbage") is None


def test_parse_labels():
    assert imap.parse_labels(b'"\\\\Inbox" "\\\\Important" Work "My \\"Label\\""') == [
        "\\Inbox", "\\Important", "Work", 'My "Label"'
    ]


def test_imap_date_is_locale_free():
    assert imap.imap_date(datetime(2026, 3, 4)) == "04-Mar-2026"


def test_include_read_drops_unread_filter():
    conn = FakeIMAP(MSGS)
    imap.fetch_new_mail(host="imap.example.com", port=993, user="me", password="pw", lookback_hours=72,
                        max_emails=50, is_seen=lambda k: False, now=NOW, connect=lambda h, p: conn, include_read=True)
    query = conn.commands[0][1][1]
    assert "is:unread" not in query and f"after:{int((NOW - timedelta(hours=72)).timestamp())}" in query
    conn = FakeIMAP(MSGS, gmail=False)
    imap.fetch_new_mail(host="imap.example.com", port=993, user="me", password="pw", lookback_hours=72,
                        max_emails=50, is_seen=lambda k: False, now=NOW, connect=lambda h, p: conn, include_read=True)
    assert conn.commands[0] == ("SEARCH", ("SINCE", "21-Dec-2026"))

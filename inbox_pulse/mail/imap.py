"""Read-only IMAP fetch of recent unread mail.

* The mailbox is opened with EXAMINE (select readonly=True) and every body
  fetch uses BODY.PEEK, so nothing is ever marked read or changed.
* Gmail: X-GM-RAW search skips the Promotions/Social/Updates/Forums tabs, and
  X-GM-LABELS tells us if Gmail marked a message \\Important.
* Other servers: UNSEEN SINCE <date>.
* IMAP SINCE only has day granularity, so the exact "last N hours" window is
  always enforced on the client from INTERNALDATE as a safety net.
"""

from __future__ import annotations

import imaplib
import re
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Protocol

from ..log import SafeError, err_name, get_logger
from .parse import Email, parse_message

log = get_logger("imap")

GMAIL_SKIP = "-category:promotions -category:social -category:updates -category:forums"
HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE FROM SUBJECT)]"
BODY_PART = "BODY.PEEK[]<0.65536>"  # first 64 KB is plenty for headers + text
CHUNK = 50
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_UID_RE = re.compile(rb"\bUID (\d+)")
_DATE_RE = re.compile(rb'INTERNALDATE "([^"]+)"')
_LABELS_RE = re.compile(rb"X-GM-LABELS \(([^)]*)\)")
_LABEL_TOKEN = re.compile(rb'"((?:[^"\\]|\\.)*)"|([^\s"]+)')
_START_RE = re.compile(rb"^\d+ \(")


class ImapError(SafeError):
    """Safe-to-log IMAP failure (message never contains mailbox content)."""


class IMAPConn(Protocol):  # the subset of imaplib.IMAP4 we use
    capabilities: tuple

    def login(self, user: str, password: str): ...
    def capability(self): ...
    def select(self, mailbox: str = ..., readonly: bool = ...): ...
    def uid(self, command: str, *args): ...
    def logout(self): ...


@dataclass
class FetchResult:
    emails: list[Email] = field(default_factory=list)
    path: str = ""
    candidates: int = 0  # unread in window, before dropping already-seen
    skipped_seen: int = 0
    deferred: int = 0  # new but over max_emails_per_run; picked up next run


def imap_date(dt: datetime) -> str:
    return f"{dt.day:02d}-{_MONTHS[dt.month - 1]}-{dt.year}"


def parse_internaldate(raw: bytes) -> datetime | None:
    try:
        text = raw.decode("ascii").strip()
        day, mon, rest = text.split("-", 2)
        month = _MONTHS.index(mon.title()) + 1
        year_time, _, tz = rest.rpartition(" ")
        year, _, hms = year_time.partition(" ")
        h, m, s = (int(x) for x in hms.split(":"))
        sign = 1 if tz[0] == "+" else -1
        offset = timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5])) * sign
        return datetime(int(year), month, int(day), h, m, s, tzinfo=timezone(offset))
    except (ValueError, IndexError):
        return None


def parse_labels(raw: bytes) -> list[str]:
    labels = []
    for quoted, bare in _LABEL_TOKEN.findall(raw):
        token = quoted.replace(b"\\\\", b"\\").replace(b'\\"', b'"') if quoted else bare
        labels.append(token.decode("utf-8", "replace"))
    return labels


@dataclass
class _Record:
    meta: bytes = b""
    literal: bytes = b""


def parse_fetch(data: Iterable) -> dict[str, _Record]:
    """Group an imaplib FETCH response into records keyed by UID.

    imaplib returns tuples (meta-with-literal-marker, literal) followed by
    bytes fragments that continue the same response (some servers put UID or
    X-GM-LABELS after the literal). Plain bytes starting with "<n> (" begin a
    new literal-free response.
    """
    records: list[_Record] = []
    for item in data or []:
        if isinstance(item, tuple):
            records.append(_Record(meta=bytes(item[0]), literal=bytes(item[1] or b"")))
        elif isinstance(item, (bytes, bytearray)):
            if _START_RE.match(item) or not records:
                records.append(_Record(meta=bytes(item)))
            else:
                records[-1].meta += b" " + bytes(item)
    out: dict[str, _Record] = {}
    for rec in records:
        m = _UID_RE.search(rec.meta)
        if m:
            out[m.group(1).decode()] = rec
    return out


def _chunks(items: list[str], size: int = CHUNK) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _search(conn: IMAPConn, *criteria: str) -> list[str] | None:
    try:
        typ, data = conn.uid("SEARCH", *criteria)
    except (imaplib.IMAP4.error, OSError) as exc:
        log.debug("search variant rejected (%s)", err_name(exc))
        return None
    if typ != "OK":
        return None
    found: list[str] = []
    for chunk in data or []:
        if isinstance(chunk, (bytes, bytearray)):
            found.extend(x.decode() for x in chunk.split())
    return found


def is_gmail(conn: IMAPConn, host: str) -> bool:
    caps: set[str] = {str(c).upper() for c in getattr(conn, "capabilities", ()) or ()}
    try:
        typ, data = conn.capability()
        if typ == "OK" and data and data[0]:
            caps |= {c.upper() for c in data[0].decode("ascii", "replace").split()}
    except (imaplib.IMAP4.error, OSError):
        pass
    host = host.lower()
    return "X-GM-EXT-1" in caps or host.endswith("gmail.com") or host.endswith("googlemail.com")


def search_mail(conn: IMAPConn, gmail: bool, since: datetime, include_read: bool = False) -> tuple[list[str], str]:
    """Unread mail since `since` (include_read=True drops the unread filter; testing only)."""
    since_day = imap_date((since - timedelta(days=1)).astimezone(timezone.utc))
    unread = "" if include_read else "is:unread "
    if gmail:
        after = int(since.timestamp())
        uids = _search(conn, "X-GM-RAW", f'"{unread}after:{after} {GMAIL_SKIP}"')
        if uids is not None:
            return uids, "gmail-raw-after"
        uids = _search(conn, "X-GM-RAW", f'"{unread}{GMAIL_SKIP}"', "SINCE", since_day)
        if uids is not None:
            return uids, "gmail-raw-since"
    criteria = ("SINCE", since_day) if include_read else ("UNSEEN", "SINCE", since_day)
    uids = _search(conn, *criteria)
    if uids is None:
        raise ImapError("search failed")
    return uids, "generic"


def _fetch(conn: IMAPConn, uids: list[str], items: str) -> dict[str, _Record]:
    out: dict[str, _Record] = {}
    for chunk in _chunks(uids):
        try:
            typ, data = conn.uid("FETCH", ",".join(chunk), f"({items})")
        except (imaplib.IMAP4.error, OSError) as exc:
            raise ImapError(f"fetch failed ({err_name(exc)})") from None
        if typ != "OK":
            raise ImapError("fetch failed")
        out.update(parse_fetch(data))
    return out


def default_connect(host: str, port: int) -> IMAPConn:
    return imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=30)


def fetch_new_mail(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    lookback_hours: int,
    max_emails: int,
    is_seen: Callable[[str], bool],
    now: datetime,
    connect: Callable[[str, int], IMAPConn] = default_connect,
    include_read: bool = False,
) -> FetchResult:
    since = now - timedelta(hours=lookback_hours)
    try:
        conn = connect(host, port)
    except (imaplib.IMAP4.error, OSError) as exc:
        raise ImapError(f"connect failed ({err_name(exc)})") from None
    try:
        try:
            conn.login(user, password)
        except imaplib.IMAP4.error:
            raise ImapError("login failed: check IMAP_USER / IMAP_APP_PASSWORD and that IMAP is enabled") from None
        gmail = is_gmail(conn, host)
        typ, _ = conn.select("INBOX", readonly=True)  # EXAMINE: read-only
        if typ != "OK":
            raise ImapError("could not open INBOX read-only")

        uids, path = search_mail(conn, gmail, since, include_read)
        result = FetchResult(path=path)
        if not uids:
            return result

        # Pass 1: cheap headers to compute hashes and drop already-processed mail.
        meta_items = f"UID INTERNALDATE {'X-GM-LABELS ' if gmail else ''}{HEADER_FIELDS}"
        headers = _fetch(conn, uids, meta_items)
        fresh: list[tuple[str, datetime | None, list[str]]] = []
        for uid, rec in headers.items():
            dm = _DATE_RE.search(rec.meta)
            received = parse_internaldate(dm.group(1)) if dm else None
            head = parse_message(rec.literal, uid=uid, received=received)
            received = head.received
            if received is not None and received < since:
                continue  # client-side window: IMAP SINCE is day-granular
            result.candidates += 1
            if is_seen(head.key):
                result.skipped_seen += 1
                continue
            lm = _LABELS_RE.search(rec.meta)
            fresh.append((uid, received, parse_labels(lm.group(1)) if lm else []))

        fresh.sort(key=lambda t: int(t[0]) if t[0].isdigit() else 0, reverse=True)  # newest first
        result.deferred = max(0, len(fresh) - max_emails)
        fresh = fresh[:max_emails]
        if not fresh:
            return result

        # Pass 2: bodies (PEEK, first 64 KB) for new mail only.
        bodies = _fetch(conn, [u for u, _, _ in fresh], f"UID {BODY_PART}")
        for uid, received, labels in fresh:
            rec = bodies.get(uid)
            if rec is None or not rec.literal:
                continue
            result.emails.append(parse_message(rec.literal, uid=uid, received=received, labels=labels))
        return result
    finally:
        try:
            conn.logout()
        except Exception:  # logout failures are irrelevant
            pass

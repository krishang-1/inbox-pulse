"""Turn raw RFC 5322 bytes into a small, decoded Email record (stdlib only)."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import message_from_bytes
from email.header import Header, decode_header
from email.message import Message
from email.policy import compat32
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

from ..state import message_key

MAX_BODY_CHARS = 4000
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u034f\u00ad]")
_WS = re.compile(r"\s+")


@dataclass
class Email:
    key: str
    uid: str
    message_id: str | None
    sender_name: str
    sender_email: str
    subject: str
    body: str
    received: datetime | None
    list_unsubscribe: bool = False
    precedence: str = ""
    auto_submitted: str = ""
    gmail_important: bool = False
    labels: list[str] = field(default_factory=list)

    @property
    def sender_domain(self) -> str:
        return self.sender_email.rpartition("@")[2]

    @property
    def display_sender(self) -> str:
        return self.sender_name or self.sender_email or "(unknown sender)"


def _safe_charset(charset: str | None) -> str:
    if not charset:
        return "utf-8"
    charset = charset.strip().strip('"').lower()
    if charset in {"unknown-8bit", "x-unknown", "default"}:
        return "utf-8"
    try:
        codecs.lookup(charset)
    except LookupError:
        return "utf-8"
    return charset


def _unsurrogate(text: str) -> str:
    """compat32 keeps raw 8-bit header bytes as surrogates; turn them into text."""
    try:
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeError:
        return text.encode("utf-8", "replace").decode("utf-8", "replace")


def decode_header_value(value: object) -> str:
    """Decode RFC 2047 encoded words; unknown charsets and bad bytes are replaced."""
    if value is None:
        return ""
    if isinstance(value, Header):
        value = str(value)
    text = _unsurrogate(str(value))
    try:
        parts = decode_header(text)
    except Exception:  # malformed encoded words: keep the raw text
        return _WS.sub(" ", text).strip()
    out = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(_safe_charset(charset), errors="replace"))
        else:
            out.append(chunk)
    return _WS.sub(" ", "".join(out)).strip()


class _HTMLText(HTMLParser):
    _SKIP = {"script", "style", "head", "title", "noscript", "template"}
    _BLOCK = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "article"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # very broken HTML: fall back to crude tag stripping
        return re.sub(r"<[^>]+>", " ", html)
    return "".join(parser.parts)


def normalise_text(text: str) -> str:
    text = _ZERO_WIDTH.sub("", text.replace("\xa0", " "))
    return _WS.sub(" ", text).strip()


# --- body cleanup: runs before the LLM sees the body and before rule-path snippets ---
_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"')\]]+")
_LINKS = re.compile(r"\[link\](?:[\s|,;:()\-]*\[link\])+")
# "On Mon, 23 Dec 2026 at 10:00, Ann <a@b.com> wrote:" (sometimes wrapped onto two lines)
_REPLY_HEADER = re.compile(r"(?im)^[ \t]*On\b[^\n]{0,300}(?:\n[^\n]{0,300})?\bwrote:[ \t]*$")
_SIG_DELIM = re.compile(r"(?m)^--[ \t]*$")
_SENT_FROM = re.compile(r"(?im)^[ \t]*Sent from my\b")
_FOOTER = re.compile(r"(?i)view (?:it |this (?:email )?)?in (?:your |a )?browser|unsubscribe|manage (?:your )?preferences|you are receiving this|you're receiving this")


FOOTER_WINDOW = 15  # footer phrases are only stripped from the last N non-empty lines


def _drop_footer_lines(text: str) -> str:
    lines = text.split("\n")
    non_empty = [i for i, ln in enumerate(lines) if ln.strip()]
    tail = set(non_empty[-FOOTER_WINDOW:])
    return "\n".join(ln for i, ln in enumerate(lines) if not (i in tail and _FOOTER.search(ln)))


def _cut_at(text: str, pattern: re.Pattern) -> str:
    m = pattern.search(text)
    return text[: m.start()] if m else text


def clean_body(text: str) -> str:
    """Strip what is noise to a reader: links, quoted replies, signatures, footers."""
    text = _ZERO_WIDTH.sub("", text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " "))
    text = _cut_at(text, _REPLY_HEADER)  # quoted reply and everything after
    lines = [ln for ln in text.split("\n") if not ln.lstrip().startswith(">")]
    text = "\n".join(lines)
    text = _cut_at(text, _SIG_DELIM)  # "-- " signature delimiter
    text = _cut_at(text, _SENT_FROM)  # "Sent from my iPhone"
    text = _drop_footer_lines(text)  # only near the end: "please unsubscribe me" mid-body stays
    text = _URL.sub("[link]", text)
    text = _LINKS.sub("[link]", text)
    return _WS.sub(" ", text).strip()


def _decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)  # undoes base64 / quoted-printable
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    if isinstance(payload, str):
        return payload
    return payload.decode(_safe_charset(part.get_content_charset()), errors="replace")


def _is_attachment(part: Message) -> bool:
    disposition = (part.get("Content-Disposition") or "").lower()
    return "attachment" in disposition or part.get_filename() is not None


def extract_body(msg: Message) -> str:
    plain: str | None = None
    html: str | None = None
    for part in msg.walk():
        if part.is_multipart() or _is_attachment(part):
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain" and plain is None:
            plain = _decode_part(part)
        elif ctype == "text/html" and html is None:
            html = _decode_part(part)
    if plain and plain.strip():
        text = plain
    elif html:
        text = html_to_text(html)
    else:
        text = ""
    return clean_body(text)[:MAX_BODY_CHARS]


def _header_date(msg: Message) -> datetime | None:
    raw = msg.get("Date")
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(str(raw))
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fallback_key_material(date: str, sender: str, subject: str) -> str:
    return f"{date}|{sender}|{subject}"


def parse_message(
    raw: bytes,
    uid: str = "",
    received: datetime | None = None,
    labels: list[str] | None = None,
) -> Email:
    msg = message_from_bytes(raw, policy=compat32)
    from_header = decode_header_value(msg.get("From"))
    name, addr = parseaddr(from_header)
    subject = decode_header_value(msg.get("Subject"))
    message_id = decode_header_value(msg.get("Message-ID")) or None
    labels = labels or []
    return Email(
        key=message_key(message_id, fallback_key_material(str(msg.get("Date", "")), from_header, subject)),
        uid=uid,
        message_id=message_id,
        sender_name=name.strip().strip('"'),
        sender_email=addr.strip().lower(),
        subject=subject,
        body=extract_body(msg),
        received=received or _header_date(msg),
        list_unsubscribe=bool(msg.get("List-Unsubscribe")),
        precedence=str(msg.get("Precedence", "")).strip().lower(),
        auto_submitted=str(msg.get("Auto-Submitted", "")).strip().lower(),
        gmail_important=any(label.lstrip("\\").lower() == "important" for label in labels),
        labels=labels,
    )

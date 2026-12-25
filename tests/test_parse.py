from inbox_pulse.mail.parse import decode_header_value, html_to_text, parse_message
from tests.conftest import FIXTURES


def load(name: str):
    return parse_message((FIXTURES / name).read_bytes(), uid="1")


def test_html_only_is_stripped():
    e = load("html_only.eml")
    assert "Dear student" in e.body
    assert "exam timetable is now & finally published" in e.body
    assert "Fees due by 5 January" in e.body
    for junk in ("IGNORE TITLE", "IGNORE_SCRIPT", "color:red", "<p>"):
        assert junk not in e.body
    assert e.sender_email == "exams@uni.example.edu" and e.sender_domain == "uni.example.edu"


def test_quoted_printable():
    e = load("quoted_printable.eml")
    assert "résumé" in e.body
    assert "soft-wrapped" in e.body  # soft line break joined


def test_base64():
    e = load("base64.eml")
    assert e.body.startswith("Your interview is confirmed for Monday 10:00. Café")


def test_windows_1252():
    e = load("windows1252.eml")
    assert "\u201chello\u201d" in e.body and "\u20ac100" in e.body


def test_unknown_charset_replaced_not_crashed():
    e = load("unknown_charset.eml")
    assert e.body.startswith("Bad byte here:") and "\ufffd" in e.body and e.body.endswith("end.")


def test_rfc2047_subject_and_sender():
    e = load("rfc2047.eml")
    assert e.subject == "🎉 Offer letter für dich"
    assert e.sender_name == "José García"
    assert e.sender_email == "jose@example.com"


def test_multipart_prefers_plain_and_skips_attachments():
    e = load("multipart_attachment.eml")
    assert e.body == "Your statement is attached. Unusual login detected."
    assert "SHOULD_NOT_APPEAR" not in e.body and "HTML VERSION" not in e.body


def test_bulk_headers():
    e = load("newsletter.eml")
    assert e.list_unsubscribe and e.precedence == "bulk"
    assert not load("base64.eml").list_unsubscribe


def test_message_key_stable_and_from_message_id():
    a, b = load("base64.eml"), load("base64.eml")
    assert a.key == b.key and len(a.key) == 64


def test_gmail_important_label():
    raw = (FIXTURES / "base64.eml").read_bytes()
    assert parse_message(raw, labels=["\\Inbox", "\\Important"]).gmail_important
    assert not parse_message(raw, labels=["\\Inbox"]).gmail_important


def test_decode_header_garbage():
    assert decode_header_value("=?bogus-charset?Q?caf=E9?=") == "caf\ufffd"
    assert decode_header_value(None) == ""
    assert decode_header_value("  plain\r\n  folded ") == "plain folded"


def test_html_to_text_broken_html():
    assert "text" in html_to_text("<div><p>text<b>unclosed")


def test_no_message_id_still_keyed():
    raw = b"From: a@b.com\nSubject: hi\nDate: Thu, 24 Dec 2026 10:00:00 +0000\n\nbody\n"
    e = parse_message(raw)
    assert e.message_id is None and len(e.key) == 64

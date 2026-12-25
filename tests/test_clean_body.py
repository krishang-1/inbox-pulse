import pytest

from inbox_pulse.mail.parse import clean_body, parse_message


def test_urls_become_link():
    assert clean_body("Pay at https://bank.example.com/pay?id=1&x=2 today") == "Pay at [link] today"
    assert clean_body("see www.example.com/a.") == "see [link]"
    assert clean_body("(http://a.com) and <https://b.com/x>") == "([link]) and <[link]>"


def test_runs_of_links_collapse():
    assert clean_body("Links: https://a.com | https://b.com, https://c.com end") == "Links: [link] end"


@pytest.mark.parametrize(
    "header",
    [
        "On Mon, 23 Dec 2026 at 10:00, Ann <ann@example.com> wrote:",
        "On Mon, Dec 23, 2026 at 10:00 AM Ann Lee <ann@example.com>\nwrote:",
        "  On 23/12/2026 10:00, Ann wrote:",
    ],
)
def test_quoted_reply_header_cuts_everything_after(header):
    text = f"Sounds good, see you Monday.\n\n{header}\nOld message text\nmore old text"
    assert clean_body(text) == "Sounds good, see you Monday."


def test_quote_lines_removed():
    text = "My answer is yes.\n> did you get the file?\n>> older\nThanks"
    assert clean_body(text) == "My answer is yes. Thanks"


def test_on_without_wrote_is_kept():
    assert clean_body("On Monday we meet at 10.\nBring notes.") == "On Monday we meet at 10. Bring notes."


def test_signature_delimiter():
    assert clean_body("Meeting moved to 3pm.\n-- \nAnn Lee\nProfessor") == "Meeting moved to 3pm."
    assert clean_body("Meeting moved.\n--\nAnn") == "Meeting moved."
    assert clean_body("a -- b stays") == "a -- b stays"  # only a delimiter on its own line


def test_sent_from_my():
    assert clean_body("Running late, 10 min.\n\nSent from my iPhone") == "Running late, 10 min."
    assert clean_body("Ok\nSent from my Galaxy\nextra") == "Ok"


@pytest.mark.parametrize(
    "footer",
    [
        "View in browser",
        "View this email in your browser",
        "Click here to unsubscribe.",
        "Manage preferences | Help",
        "Manage your preferences",
        "You are receiving this because you signed up.",
        "You're receiving this email from Shop.",
    ],
)
def test_footer_lines_dropped(footer):
    assert clean_body(f"Your order shipped.\n{footer}\nOrder #123") == "Your order shipped. Order #123"


def test_whitespace_collapsed_and_zero_width_removed():
    assert clean_body("  a\u200b\u200c b \n\n\t c\xa0 d  ") == "a b c d"


def test_cleanup_applied_to_parsed_html_mail():
    raw = (
        b"From: Shop <shop@example.com>\nSubject: Shipped\nContent-Type: text/html; charset=utf-8\n\n"
        b"<html><body><p><a href='https://x.com/v'>View in browser</a></p>"
        b"<p>Your parcel ships today: https://track.example.com/123</p>"
        b"<p>You are receiving this because you bought something. <a href='#'>Unsubscribe</a></p></body></html>"
    )
    assert parse_message(raw).body == "Your parcel ships today: [link]"


def test_cleanup_applied_to_plain_reply():
    raw = (
        b"From: Ann <ann@example.com>\nSubject: Re: plan\nContent-Type: text/plain; charset=utf-8\n\n"
        b"Yes, Friday works.\n\n-- \nAnn\n\nOn Thu, 24 Dec 2026, Me <me@example.com> wrote:\n> Friday?\n"
    )
    assert parse_message(raw).body == "Yes, Friday works."


def test_rule_path_snippet_uses_clean_body():
    from inbox_pulse.main import snippet

    raw = b"From: a@b.com\nSubject: s\n\nCall me https://zoom.example.com/j/123\nSent from my phone\n"
    assert snippet(parse_message(raw).body) == "Call me [link]"


def test_unsubscribe_request_mid_body_is_kept():
    body = "\n".join(
        ["Hi there,", "please unsubscribe me from the list", "I no longer need the updates."]
        + [f"Paragraph {i} of my message." for i in range(1, 16)]
        + ["Thanks, Ann", "Unsubscribe | Manage preferences"]
    )
    out = clean_body(body)
    assert "please unsubscribe me from the list" in out  # mid-body: outside the last 15 lines
    assert "Manage preferences" not in out and out.endswith("Thanks, Ann")


def test_footer_window_counts_non_empty_lines_only():
    body = "Line one\nYou are receiving this because you joined.\n" + "\n\n\n" * 30 + "Last line"
    assert clean_body(body) == "Line one Last line"  # blank lines don't push it out of the window
    long = "You are receiving this because you joined.\n" + "\n".join(f"l{i}" for i in range(15))
    assert clean_body(long).startswith("You are receiving this")  # 16th from the end: kept

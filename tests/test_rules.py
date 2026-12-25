from datetime import datetime, timezone

import pytest

from inbox_pulse.config import Rules
from inbox_pulse.mail.parse import Email
from inbox_pulse.rules import decide, is_known_contact


def mk(sender="person@example.com", subject="hello", **kw) -> Email:
    return Email(
        key="k", uid="1", message_id="<m>", sender_name="P", sender_email=sender, subject=subject,
        body="b", received=datetime(2026, 12, 25, tzinfo=timezone.utc), **kw,
    )


@pytest.fixture
def rules() -> Rules:
    return Rules(
        vip_senders=["boss@corp.com"],
        vip_domains=["uni.edu"],
        always_keywords=["urgent", "offer letter"],
        known_contacts=["friend@gmail.com"],
        blocked_senders=["spam@corp.com"],
        blocked_domains=["junk.io"],
        promo_keywords=["% off", "sale"],
    )


@pytest.mark.parametrize(
    "email,verdict,rule",
    [
        (mk("boss@corp.com"), "alert", "vip_sender"),
        (mk("prof@cs.uni.edu"), "alert", "vip_domain"),
        (mk("x@notuni.edu"), "llm", "uncertain"),
        (mk("spam@corp.com"), "skip", "blocked"),
        (mk("a@mail.junk.io", subject="urgent"), "skip", "blocked"),
        (mk("boss@corp.com", list_unsubscribe=True), "alert", "vip_sender"),
        (mk(list_unsubscribe=True), "skip", "list_unsubscribe"),
        (mk(precedence="bulk"), "skip", "bulk_precedence"),
        (mk(auto_submitted="auto-generated"), "skip", "auto_submitted"),
        (mk(auto_submitted="no"), "llm", "uncertain"),
        (mk("no-reply@bank.com"), "skip", "noreply"),
        (mk("noreply@x.com"), "skip", "noreply"),
        (mk("notifications@slack.com"), "skip", "noreply"),
        (mk("notifications@github.com", list_unsubscribe=True), "skip", "list_unsubscribe"),  # not a security sender
        (mk("noreply@github.com", subject="Your weekly digest"), "llm", "security"),  # exact security sender
        (mk(subject="URGENT: 50% off today"), "skip", "promo_keyword"),
        (mk(subject="Your Offer Letter"), "alert", "keyword"),
        (mk(subject="Urgent!"), "alert", "keyword"),
        (mk(subject="insurgent movie night"), "llm", "uncertain"),  # word boundary
        (mk(subject="Wholesale prices"), "llm", "uncertain"),  # 'sale' is a whole word only
    ],
)
def test_decide(rules, email, verdict, rule):
    d = decide(email, rules)
    assert (d.verdict, d.rule) == (verdict, rule)


def test_list_unsubscribe_can_be_disabled(rules):
    rules.skip_list_unsubscribe = False
    assert decide(mk(list_unsubscribe=True), rules).verdict == "llm"


def test_known_contact(rules):
    assert is_known_contact(mk("friend@gmail.com"), rules)
    assert is_known_contact(mk("boss@corp.com"), rules)
    assert is_known_contact(mk("a@uni.edu"), rules)
    assert is_known_contact(mk(gmail_important=True), rules)
    assert not is_known_contact(mk(), rules)

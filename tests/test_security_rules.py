"""Security-signal routing on realistic emails, using the example config's defaults."""

from datetime import datetime, timezone

import pytest
import yaml

from inbox_pulse import main as m
from inbox_pulse.config import Config, Rules
from inbox_pulse.mail.imap import FetchResult
from inbox_pulse.mail.parse import parse_message
from inbox_pulse.rules import decide
from tests.conftest import FIXTURES, ROOT
from tests.test_main import FakeClassifier, FakeNotifier

SEC = FIXTURES / "security"


@pytest.fixture
def rules() -> Rules:
    data = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))["rules"]
    data["vip_senders"] = ["rao@uni.example.edu"]
    data["vip_domains"] = ["uni.example.edu"]
    return Rules.model_validate(data)


def load(name):
    return parse_message((SEC / name).read_bytes(), uid="1")


@pytest.mark.parametrize(
    "fixture,verdict,rule",
    [
        ("google_security_alert.eml", "llm", "security"),  # from no-reply@, would be skipped as noreply
        ("github_pat.eml", "llm", "security"),  # from noreply@github.com
        ("instagram_new_login.eml", "llm", "security"),  # has List-Unsubscribe
        ("google_otp.eml", "skip", "noreply"),  # one-time code: normal rules, never reaches the LLM
        ("github_pr_comment.eml", "skip", "list_unsubscribe"),  # notifications@github.com: normal bulk rules
        ("college_newsletter.eml", "llm", "vip_domain_bulk"),  # VIP domain + bulk: LLM, not auto-alert
        ("vip_newsletter.eml", "alert", "vip_sender"),  # VIP exact sender beats bulk
    ],
)
def test_fixture_routing(rules, fixture, verdict, rule):
    d = decide(load(fixture), rules)
    assert (d.verdict, d.rule) == (verdict, rule)


def test_example_config_has_security_defaults(rules):
    assert "security alert" in rules.security_keywords and "2fa" in rules.security_keywords
    assert rules.security_senders == ["no-reply@accounts.google.com", "noreply@github.com"]
    assert rules.security_exclude_keywords == ["verification code", "otp", "your code"]


@pytest.mark.parametrize(
    "subject,security",
    [
        ("Your OTP is 4821", False),
        ("Here is your code", False),
        ("2-Step Verification turned off", True),
        ("Unusual activity on your account", True),
        ("New API key created", True),
        ("Hotpot recipes", False),  # 'otp' only as a whole word
    ],
)
def test_subject_signals(rules, subject, security):
    from inbox_pulse.mail.parse import Email
    from inbox_pulse.rules import is_security_signal

    e = Email(key="k", uid="1", message_id=None, sender_name="", sender_email="x@shop.example.com",
              subject=subject, body="", received=None)
    assert is_security_signal(e, rules) is security


def test_security_senders_are_exact_addresses(rules):
    from inbox_pulse.rules import is_security_signal

    e = load("google_security_alert.eml")
    e.subject = "Your account info"  # no keyword: only the sender can make it a signal
    assert is_security_signal(e, rules)  # no-reply@accounts.google.com is listed
    for sender in ("notifications@github.com", "no-reply@mail.accounts.google.com", "x@github.com"):
        e.sender_email = sender
        assert not is_security_signal(e, rules), sender
    e.subject = "New sign-in from Linux"  # subject keyword works from any sender
    assert is_security_signal(e, rules)


def test_otp_from_security_sender_is_not_a_signal(rules):
    e = load("google_otp.eml")
    assert e.sender_email == "no-reply@accounts.google.com"
    assert decide(e, rules).verdict == "skip"


def _run(tmp_path, emails, classifier, rules):
    cfg = Config(what_matters_to_me="security", rules=rules)
    notifier = FakeNotifier()
    code = m.run(cfg, now=datetime(2026, 12, 25, 12, tzinfo=timezone.utc), dry_run=False,
                 state_path=str(tmp_path / "s.json"), fetch=lambda is_seen: FetchResult(emails=emails),
                 classifier=classifier, notifier=notifier)
    return code, notifier


def test_security_fails_open_when_llm_down(tmp_path, rules):
    emails = [load("google_security_alert.eml"), load("github_pat.eml"), load("google_otp.eml")]
    clf = FakeClassifier(fail=True)
    code, notifier = _run(tmp_path, emails, clf, rules)
    assert len(clf.seen) == 2  # the OTP never reached the LLM
    assert len(notifier.texts) == 2 and all("LLM unavailable; security alert" in t for t in notifier.texts)


def test_security_goes_through_llm_judgement(tmp_path, rules):
    from inbox_pulse.classify.prompt import Verdict

    google, github = load("google_security_alert.eml"), load("github_pat.eml")
    verdicts = {
        google.key: Verdict("e1", True, 0.9, "new sign-in", "New Windows sign-in."),
        github.key: Verdict("e2", False, 0.2, "expected", "Token added."),
    }
    code, notifier = _run(tmp_path, [google, github], FakeClassifier(verdicts), rules)
    assert len(notifier.texts) == 1 and "new sign-in" in notifier.texts[0]

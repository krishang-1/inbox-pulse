from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest

from inbox_pulse import main as m
from inbox_pulse.classify.prompt import Verdict
from inbox_pulse.classify.providers import Stats
from inbox_pulse.config import Config, QuietHours
from inbox_pulse.mail.imap import FetchResult
from inbox_pulse.mail.parse import Email
from inbox_pulse.notify.base import Notifier, NotifyError
from inbox_pulse.state import State

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def mk(key, sender="person@example.com", subject="hello", body="some body text", **kw) -> Email:
    return Email(key=key, uid=key, message_id=None, sender_name="P", sender_email=sender,
                 subject=subject, body=body, received=NOW, **kw)


def cfg(**kw) -> Config:
    base = {
        "what_matters_to_me": "exams",
        "rules": {"vip_senders": ["boss@corp.com"], "known_contacts": ["friend@x.com"]},
    }
    base.update(kw)
    return Config.model_validate(base)


class FakeClassifier:
    def __init__(self, verdicts=None, fail=False):
        self.verdicts = verdicts or {}
        self.fail = fail
        self.seen = []
        self.stats = Stats()

    def classify(self, emails, what):
        self.seen.extend(e.key for e in emails)
        if self.fail:
            return {}
        return {e.key: self.verdicts[e.key] for e in emails if e.key in self.verdicts}


class FakeNotifier(Notifier):
    name = "fake"

    def __init__(self, fail=False):
        self.texts = []
        self.fail = fail

    def send_text(self, text):
        if self.fail:
            raise NotifyError("http 500")
        self.texts.append(text)


def v(key, important, score=0.9):
    return Verdict(id="e1", important=important, score=score, reason="because", summary="short summary")


EMAILS = [
    mk("vip", sender="boss@corp.com", subject="Board meeting"),
    mk("news", sender="noreply@shop.com", list_unsubscribe=True),
    mk("imp", subject="Interview"),
    mk("meh", subject="Lunch?"),
]


def do_run(tmp_path, emails=EMAILS, classifier=None, notifier=None, dry_run=False, config=None, state=None):
    path = tmp_path / "state.json"
    if state is not None:
        state.save(path)
    classifier = classifier if classifier is not None else FakeClassifier({"imp": v("imp", True), "meh": v("meh", False)})
    notifier = notifier if notifier is not None else FakeNotifier()

    def fetch(is_seen):
        return FetchResult(emails=[e for e in emails if not is_seen(e.key)], path="gmail-raw-after")

    code = m.run(config or cfg(), now=NOW, dry_run=dry_run, state_path=str(path), fetch=fetch,
                 classifier=classifier, notifier=notifier)
    return code, State.load(path), classifier, notifier


def test_full_run(tmp_path):
    code, state, clf, notif = do_run(tmp_path)
    assert code == 0
    assert clf.seen == ["imp", "meh"]  # only uncertain mail reaches the LLM
    assert len(notif.texts) == 2
    assert notif.texts[0].startswith("📧 *Important* — P\n*Board meeting*") and "_why: VIP sender_" in notif.texts[0]
    assert "short summary" in notif.texts[1] and "_why: because_" in notif.texts[1]
    assert all(state.is_seen(k) for k in ("vip", "news", "imp", "meh"))


def test_second_run_is_deduped(tmp_path):
    do_run(tmp_path)
    code, _, clf, notif = do_run(tmp_path, classifier=FakeClassifier())
    assert code == 0 and clf.seen == [] and notif.texts == []


def test_dry_run_sends_and_saves_nothing(tmp_path, capsys):
    code, state, _, notif = do_run(tmp_path, dry_run=True)
    assert code == 0 and notif.texts == [] and state.seen == {}
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "alert" in out and "fetched 4" in out
    assert "Board meeting" not in out  # content only with LOG_LEVEL=DEBUG


def test_dry_run_debug_shows_content_locally(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    do_run(tmp_path, dry_run=True)
    captured = capsys.readouterr()
    assert "Board meeting" in captured.err and "imap path used: gmail-raw-after" in captured.err


def test_fail_open(tmp_path):
    emails = [mk("friend", sender="friend@x.com"), mk("gimp", gmail_important=True), mk("stranger")]
    code, state, _, notif = do_run(tmp_path, emails=emails, classifier=FakeClassifier(fail=True))
    assert len(notif.texts) == 2 and all("LLM unavailable" in t for t in notif.texts)
    assert state.is_seen("friend") and state.is_seen("gimp")
    assert not state.is_seen("stranger")  # left for the next run


def test_no_classifier_configured_fails_open(tmp_path):
    path = tmp_path / "s.json"
    code = m.run(cfg(), now=NOW, dry_run=False, state_path=str(path),
                 fetch=lambda is_seen: FetchResult(emails=[mk("stranger")]), classifier=None, notifier=FakeNotifier())
    assert code == 0 and not State.load(path).is_seen("stranger")


def test_delivery_failure_becomes_pending_then_retried(tmp_path):
    code, state, _, _ = do_run(tmp_path, notifier=FakeNotifier(fail=True))
    assert code == 1
    assert state.is_pending("vip") and state.is_pending("imp")
    assert state.is_seen("news") and state.is_seen("meh")
    code, state, clf, notif = do_run(tmp_path, classifier=FakeClassifier())
    assert code == 0 and clf.seen == []  # pending mail skips the LLM
    assert len(notif.texts) == 2 and all("resend" in t for t in notif.texts)
    assert state.is_seen("vip") and not state.is_pending("vip")


def test_over_cap_sends_one_combined(tmp_path):
    emails = [mk(f"v{i}", sender="boss@corp.com", subject=f"S{i}") for i in range(7)]
    _, _, _, notif = do_run(tmp_path, emails=emails)
    assert len(notif.texts) == 1 and notif.texts[0].startswith("📧 *7 important emails*")


def test_min_score(tmp_path):
    c = cfg(llm={"min_score": 0.95})
    _, state, _, notif = do_run(tmp_path, config=c)
    assert len(notif.texts) == 1  # only the VIP; "imp" scored 0.9


@pytest.mark.parametrize(
    "now,expected",
    [(time(23, 30), True), (time(2, 0), True), (time(6, 59), True), (time(7, 0), False), (time(12, 0), False), (time(22, 59), False)],
)
def test_quiet_hours_wrap(now, expected):
    q = QuietHours(enabled=True, start=time(23, 0), end=time(7, 0))
    dt = datetime(2026, 12, 25, now.hour, now.minute, tzinfo=ZoneInfo("Asia/Kolkata"))
    assert m.in_quiet_hours(dt, q) is expected


def test_quiet_hours_same_day_and_disabled():
    q = QuietHours(enabled=True, start=time(13, 0), end=time(14, 0))
    assert m.in_quiet_hours(datetime(2026, 1, 1, 13, 30), q)
    assert not m.in_quiet_hours(datetime(2026, 1, 1, 14, 30), q)
    assert not m.in_quiet_hours(datetime(2026, 1, 1, 13, 30), QuietHours(enabled=False))


def test_main_quiet_hours_does_not_fetch(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INBOX_PULSE_CONFIG", "what_matters_to_me: x\ntimezone: UTC\nlookback_hours: 48\nquiet_hours: {enabled: true, start: '00:00', end: '23:59'}\n")
    for k, val in {"IMAP_HOST": "h", "IMAP_USER": "u", "IMAP_APP_PASSWORD": "p", "CALLMEBOT_PHONE": "1", "CALLMEBOT_APIKEY": "2"}.items():
        monkeypatch.setenv(k, val)
    called = []
    monkeypatch.setattr(m, "fetch_new_mail", lambda **kw: called.append(1))
    now = datetime.now(timezone.utc)
    if now.hour == 23 and now.minute == 59:
        pytest.skip("edge of quiet window")
    assert m.main([]) == 0 and called == []


def test_main_config_error_exit_code(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert m.main([]) == 2


def test_snippet():
    assert m.snippet("a b c", 2) == "a b…" and m.snippet("a b", 5) == "a b"


# ---------------------------------------------------------------- CLI flags

def _env_for_main(monkeypatch, tmp_path, **extra):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INBOX_PULSE_CONFIG", "what_matters_to_me: x\ntimezone: UTC\nmax_emails_per_run: 40\n")
    env = {"IMAP_HOST": "h", "IMAP_USER": "u", "IMAP_APP_PASSWORD": "p", "CALLMEBOT_PHONE": "1", "CALLMEBOT_APIKEY": "2"}
    env.update(extra)
    for k, val in env.items():
        monkeypatch.setenv(k, val)
    calls = []
    monkeypatch.setattr(m, "fetch_new_mail", lambda **kw: calls.append(kw) or FetchResult(path="generic"))
    return calls


@pytest.mark.parametrize("argv", [["--include-read"], ["--lookback-hours", "72"], ["--limit", "5"]])
def test_testing_flags_refused_without_dry_run(monkeypatch, tmp_path, argv, capsys):
    calls = _env_for_main(monkeypatch, tmp_path)
    assert m.main(argv) == 2 and calls == []
    assert "need DRY_RUN=1" in capsys.readouterr().err


def test_testing_flags_passed_through_in_dry_run(monkeypatch, tmp_path, capsys):
    calls = _env_for_main(monkeypatch, tmp_path, DRY_RUN="1")
    assert m.main(["--include-read", "--lookback-hours", "72", "--limit", "7"]) == 0
    assert calls[0]["include_read"] is True and calls[0]["lookback_hours"] == 72 and calls[0]["max_emails"] == 7
    assert "lookback 72h, limit 7, read + unread" in capsys.readouterr().out


def test_dry_run_default_limit_50(monkeypatch, tmp_path):
    calls = _env_for_main(monkeypatch, tmp_path, DRY_RUN="1")
    assert m.main([]) == 0
    assert calls[0]["max_emails"] == 50 and calls[0]["include_read"] is False and calls[0]["lookback_hours"] == 24


def test_real_run_uses_config_limit(monkeypatch, tmp_path):
    calls = _env_for_main(monkeypatch, tmp_path)
    assert m.main([]) == 0
    assert calls[0]["max_emails"] == 40 and calls[0]["include_read"] is False


@pytest.mark.parametrize("argv", [["--limit", "0"], ["--lookback-hours", "abc"], ["--lookback-hours", "100000"]])
def test_bad_flag_values(argv):
    with pytest.raises(SystemExit):
        m.parse_args(argv)


def test_test_notify_sends_one_message_without_imap(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INBOX_PULSE_CONFIG", "what_matters_to_me: x\n")
    monkeypatch.setenv("CALLMEBOT_PHONE", "919999000111")
    monkeypatch.setenv("CALLMEBOT_APIKEY", "k")
    fake = FakeNotifier()
    monkeypatch.setattr(m, "build_notifier", lambda cfg, secrets, client: fake)
    monkeypatch.setattr(m, "fetch_new_mail", lambda **kw: pytest.fail("must not read mail"))
    assert m.main(["--test-notify"]) == 0
    assert len(fake.texts) == 1 and "WhatsApp alerts are working" in fake.texts[0]
    out = capsys.readouterr()
    assert "test message sent via fake" in out.err
    assert "919999000111" not in out.err + out.out


def test_test_notify_failure_exit_code(monkeypatch, tmp_path):
    _env_for_main(monkeypatch, tmp_path)
    monkeypatch.setattr(m, "build_notifier", lambda cfg, secrets, client: FakeNotifier(fail=True))
    assert m.main(["--test-notify"]) == 1


@pytest.mark.parametrize("env,argv", [({"DRY_RUN": "1"}, ["--test-notify"]), ({"DRY_RUN": "1"}, ["--test-notify", "--include-read"])])
def test_test_notify_refused_in_dry_run(monkeypatch, tmp_path, env, argv):
    _env_for_main(monkeypatch, tmp_path, **env)
    monkeypatch.setattr(m, "build_notifier", lambda *a: pytest.fail("must not build notifier"))
    assert m.main(argv) == 2

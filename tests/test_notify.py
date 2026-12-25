import json

import httpx
import pytest

from inbox_pulse.notify.base import COMBINED_LIMIT, Alert, Notifier, NotifyError, format_alert, format_combined, group_alerts
from inbox_pulse.notify.callmebot import API_URL, CallMeBot
from inbox_pulse.notify.meta_cloud import MetaCloud, sanitize_param


def alert(i=1, **kw) -> Alert:
    base = dict(key=f"k{i}", sender=f"Prof {i}", subject=f"Exam {i}", summary="Exam moved to Monday.", reason="exam schedule change")
    base.update(kw)
    return Alert(**base)


def test_format_alert_exact():
    assert format_alert(alert()) == (
        "📧 *Important* — Prof 1\n*Exam 1*\nExam moved to Monday.\n_why: exam schedule change_"
    )


def test_format_alert_cleans_markup_and_newlines():
    text = format_alert(alert(subject="*Bold*\nline2", reason="a_b", summary=""))
    assert text == "📧 *Important* — Prof 1\n*Bold line2*\n_why: ab_"


def test_group_cap():
    five = [alert(i) for i in range(5)]
    assert group_alerts(five, 5) == [[a] for a in five]
    six = [alert(i) for i in range(6)]
    assert group_alerts(six, 5) == [six]
    assert group_alerts([], 5) == []


def test_combined_lists_all_when_short():
    text = format_combined([alert(i) for i in range(1, 7)])
    assert text.startswith("📧 *6 important emails*")
    assert "6. *Prof 6* — Exam 6" in text and "more" not in text


def test_combined_trimmed_to_fit():
    many = [alert(i, summary="x" * 150) for i in range(40)]
    text = format_combined(many)
    assert len(text) <= COMBINED_LIMIT
    assert text.rstrip().endswith("more") and "…and" in text


class Fake(Notifier):
    name = "fake"

    def __init__(self, fail_on=()):
        self.sent = []
        self.fail_on = fail_on

    def send_text(self, text):
        if len(self.sent) in self.fail_on:
            self.sent.append(None)
            raise NotifyError("http 500")
        self.sent.append(text)


def test_deliver_tracks_failures():
    n = Fake(fail_on={1})
    ok, bad = n.deliver([alert(1), alert(2), alert(3)], cap=5)
    assert [a.key for a in ok] == ["k1", "k3"] and [a.key for a in bad] == ["k2"]


def test_deliver_combined_is_one_message():
    n = Fake()
    ok, bad = n.deliver([alert(i) for i in range(7)], cap=5)
    assert len(n.sent) == 1 and len(ok) == 7 and not bad


def test_callmebot_request():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text="Message queued. You will receive it in a few seconds.")

    sleeps = []
    bot = CallMeBot("91 98765 43210", "123", httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleeps.append)
    bot.send_text("hi *there*")
    bot.send_text("again")
    req = seen[0]
    assert str(req.url).startswith(API_URL)
    assert req.url.params["phone"] == "+919876543210"
    assert req.url.params["apikey"] == "123" and req.url.params["text"] == "hi *there*"
    assert sleeps == [3.0]


@pytest.mark.parametrize(
    "response", [httpx.Response(500), httpx.Response(200, text="APIKey is invalid. Please check")]
)
def test_callmebot_errors(response):
    bot = CallMeBot("1", "2", httpx.Client(transport=httpx.MockTransport(lambda r: response)), sleep=lambda s: None)
    with pytest.raises(NotifyError) as info:
        bot.send_text("x")
    assert "2" not in str(info.value).replace("http 500", "")  # no key echoed


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("line1\nline2", "line1 line2"),
        ("tab\there", "tab here"),
        ("a    b", "a b"),
        ("a   b", "a   b"),  # 3 spaces is allowed
        ("a\r\n\r\n\tb        c", "a b c"),
        ("", "-"),
        ("   ", "-"),
        ("x" * 500, "x" * 199 + "…"),
    ],
)
def test_meta_sanitize(raw, expected):
    assert sanitize_param(raw) == expected


def test_meta_payload_and_request():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"messages": [{"id": "wamid"}]})

    m = MetaCloud("tok", "123", "+91 98765", "inbox_pulse_alert", "en", "v21.0", httpx.Client(transport=httpx.MockTransport(handler)))
    ok, bad = m.deliver([alert(1, subject="Line\nbreak", summary="")], cap=5)
    assert ok and not bad
    req = seen[0]
    assert str(req.url) == "https://graph.facebook.com/v21.0/123/messages"
    assert req.headers["authorization"] == "Bearer tok"
    body = json.loads(req.content)
    assert body["to"] == "9198765" and body["template"]["name"] == "inbox_pulse_alert"
    params = [p["text"] for p in body["template"]["components"][0]["parameters"]]
    assert params == ["Prof 1", "Line break", "-", "exam schedule change"]


def test_meta_combined_params():
    params = MetaCloud.params_for([alert(i) for i in range(6)])
    assert params[0] == "6 important emails" and "Exam 0; Exam 1" in params[1]
    assert all("\n" not in p for p in params)


def test_meta_http_error_marks_failed():
    m = MetaCloud("t", "1", "2", "n", "en", "v21.0", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(400))))
    ok, bad = m.deliver([alert()], cap=5)
    assert not ok and bad

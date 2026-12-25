import json
import re
from datetime import datetime, timezone

import httpx
import pytest

from inbox_pulse.classify.providers import (
    GEMINI_URL, GROQ_URL, OPENROUTER_URL, Classifier, build_chain, parse_retry_after,
)
from inbox_pulse.config import LLM, Secrets
from inbox_pulse.mail.parse import Email


def mk(i) -> Email:
    return Email(
        key=f"key{i}", uid=str(i), message_id=None, sender_name="A", sender_email=f"a{i}@x.com",
        subject=f"s{i}", body="b", received=datetime(2026, 12, 25, tzinfo=timezone.utc),
    )


def secrets(**kw) -> Secrets:
    base = {"imap_host": "h", "imap_user": "u", "imap_app_password": "p", "groq_api_key": "gsk"}
    base.update(kw)
    return Secrets(**base)


def ok_reply(request: httpx.Request, important=True) -> httpx.Response:
    body = json.loads(request.content)
    ids = re.findall(r'<email id="(e\d+)"', body["messages"][1]["content"])
    items = [{"id": i, "important": important, "score": 0.8, "reason": "r", "summary": "s"} for i in ids]
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(items)}}]})


class Recorder:
    def __init__(self, script):
        self.script = script  # model -> list of responses/callables, consumed in order
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        self.calls.append((model, request))
        queue = self.script.get(model, [])
        action = queue.pop(0) if queue else "ok"
        if action == "ok":
            return ok_reply(request)
        if callable(action):
            return action(request)
        return action


def make(script, llm=None, **sec):
    llm = llm or LLM()
    rec = Recorder(script)
    clock = {"t": 0.0}
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        clock["t"] += s

    client = httpx.Client(transport=httpx.MockTransport(rec))
    c = Classifier(build_chain(llm, secrets(**sec)), client, llm, sleep=sleep, clock=lambda: clock["t"])
    return c, rec, sleeps


def models(rec):
    return [m for m, _ in rec.calls]


def test_first_model_success():
    c, rec, _ = make({})
    out = c.classify([mk(1), mk(2)], "x")
    assert set(out) == {"key1", "key2"} and out["key1"].important
    assert models(rec) == ["openai/gpt-oss-20b"]
    req = rec.calls[0][1]
    assert str(req.url) == GROQ_URL and req.headers["authorization"] == "Bearer gsk"


def test_429_long_retry_after_moves_to_next_model():
    c, rec, sleeps = make({"openai/gpt-oss-20b": [httpx.Response(429, headers={"retry-after": "600"})]})
    out = c.classify([mk(1)], "x")
    assert out and models(rec) == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    assert sleeps == []


def test_429_short_retry_after_waits_once_then_retries_same_model():
    c, rec, sleeps = make({"openai/gpt-oss-20b": [httpx.Response(429, headers={"retry-after": "2"})]})
    assert c.classify([mk(1)], "x")
    assert models(rec) == ["openai/gpt-oss-20b", "openai/gpt-oss-20b"] and sleeps == [2.0]


def test_cooldown_respected_across_batches():
    llm = LLM(batch_size=1)
    c, rec, _ = make({"openai/gpt-oss-20b": [httpx.Response(429, headers={"retry-after": "120"})]}, llm=llm)
    c.classify([mk(1), mk(2)], "x")
    # second batch skips the cooling-down model entirely
    assert models(rec) == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "qwen/qwen3.8-27b"]


def test_404_model_not_found_skips_model():
    gone = httpx.Response(404, json={"error": {"code": "model_not_found"}})
    c, rec, _ = make({"openai/gpt-oss-20b": [gone]})
    assert c.classify([mk(1)], "x")
    assert models(rec) == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    assert c.chain[0].dead


def test_400_decommissioned_treated_as_gone():
    gone = httpx.Response(400, json={"error": {"code": "model_decommissioned", "message": "decommissioned"}})
    c, rec, _ = make({"openai/gpt-oss-20b": [gone]})
    assert c.classify([mk(1)], "x") and c.chain[0].dead


def test_auth_failure_skips_whole_provider_then_openrouter():
    c, rec, _ = make({"openai/gpt-oss-20b": [httpx.Response(401)]}, openrouter_api_key="or-key")
    out = c.classify([mk(1)], "x")
    assert out and models(rec) == ["openai/gpt-oss-20b", LLM().openrouter_models[0]]
    assert str(rec.calls[-1][1].url) == OPENROUTER_URL


def test_parse_failure_retries_once_on_same_model():
    bad = httpx.Response(200, json={"choices": [{"message": {"content": "sure! here it is"}}]})
    c, rec, _ = make({"openai/gpt-oss-20b": [bad]})
    assert c.classify([mk(1)], "x")
    assert models(rec) == ["openai/gpt-oss-20b", "openai/gpt-oss-20b"]
    retry_msgs = json.loads(rec.calls[1][1].content)["messages"]
    assert len(retry_msgs) == 3 and "not a valid JSON" in retry_msgs[-1]["content"]


def test_two_parse_failures_move_on():
    bad = lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "nope"}}]})  # noqa: E731
    c, rec, _ = make({"openai/gpt-oss-20b": [bad, bad]})
    assert c.classify([mk(1)], "x")
    assert models(rec) == ["openai/gpt-oss-20b"] * 2 + ["qwen/qwen3.8-27b"]


def test_all_fail_returns_unclassified():
    err = httpx.Response(500)
    script = {m: [err] for m in LLM().groq_models}
    c, rec, _ = make(script)
    assert c.classify([mk(1)], "x") == {}
    assert c.stats.batches_failed == 1


def test_timeout_moves_on():
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)

    c, rec, _ = make({"openai/gpt-oss-20b": [boom]})
    assert c.classify([mk(1)], "x")


def test_gemini_requires_opt_in():
    chain = build_chain(LLM(), secrets(gemini_api_key="g"))
    assert all(ep.provider != "gemini" for ep in chain)
    chain = build_chain(LLM(allow_gemini_free=True), secrets(gemini_api_key="g"))
    assert chain[-1].provider == "gemini" and chain[-1].url == GEMINI_URL
    assert "?" not in chain[-1].url  # no key in the query string


def test_openrouter_only_with_key():
    assert all(ep.provider != "openrouter" for ep in build_chain(LLM(), secrets()))
    assert build_chain(LLM(), secrets(groq_api_key=None)) == []


def test_gemini_last_resort_uses_header():
    script = {m: [httpx.Response(500)] for m in LLM().groq_models}
    c, rec, _ = make(script, llm=LLM(allow_gemini_free=True), gemini_api_key="gem-key")
    assert c.classify([mk(1)], "x")
    req = rec.calls[-1][1]
    assert "gem-key" not in str(req.url) and req.headers["authorization"] == "Bearer gem-key"


def test_budget_exhausted_leaves_rest_unclassified():
    llm = LLM(batch_size=1, stage_budget_seconds=5, max_wait_seconds=10)
    c, rec, sleeps = make({"openai/gpt-oss-20b": [httpx.Response(429, headers={"retry-after": "8"})]}, llm=llm)
    # 8s wait exceeds the 5s budget, so it cools down and qwen handles batch 1; batches keep going while time remains
    out = c.classify([mk(1), mk(2)], "x")
    assert sleeps == [] and len(out) == 2


@pytest.mark.parametrize("value,expected", [("3", 3.0), ("2.5", 2.5), (None, None), ("junk", None)])
def test_parse_retry_after(value, expected):
    assert parse_retry_after(value) == expected


def test_debug_log_names_answering_model(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="inbox_pulse")
    c, rec, _ = make({"openai/gpt-oss-20b": [httpx.Response(429, headers={"retry-after": "600"})]})
    c.classify([mk(1)], "x")
    assert "batch 1 (1 emails) answered by groq:qwen/qwen3.8-27b" in caplog.text


def test_openrouter_free_models_in_order_and_404_skips():
    llm = LLM()
    script = {m: [httpx.Response(500)] for m in llm.groq_models}
    script[llm.openrouter_models[0]] = [httpx.Response(404, json={"error": {"message": "No endpoints found for model"}})]
    script[llm.openrouter_models[1]] = [httpx.Response(400, json={"error": {"message": "x is not a valid model ID"}})]
    c, rec, _ = make(script, openrouter_api_key="or-key")
    assert c.classify([mk(1)], "x")
    assert models(rec)[3:] == llm.openrouter_models  # all three tried, in order
    assert [ep.dead for ep in c.chain if ep.provider == "openrouter"] == [True, True, False]
    assert all(m.endswith(":free") for m in llm.openrouter_models)


def test_legacy_openrouter_model_key_still_accepted():
    llm = LLM.model_validate({"openrouter_model": "old/model:free"})
    assert llm.openrouter_models[0] == "old/model:free" and len(llm.openrouter_models) == 4
    llm = LLM.model_validate({"openrouter_model": "a:free", "openrouter_models": ["b:free", "a:free"]})
    assert llm.openrouter_models == ["a:free", "b:free"]

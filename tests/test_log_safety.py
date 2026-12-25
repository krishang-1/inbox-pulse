"""Public GitHub Actions logs must never contain email content or phone numbers.

Two layers:
  1. Static: scan every logging/print call in inbox_pulse/ for email fields.
  2. Runtime: a full run with canary strings everywhere; none may reach logs/stdout.
"""

import ast
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from inbox_pulse import log as logmod
from inbox_pulse import main as m
from inbox_pulse.classify.providers import Classifier, build_chain
from inbox_pulse.config import Config, Secrets
from inbox_pulse.mail.imap import FetchResult
from inbox_pulse.mail.parse import Email
from inbox_pulse.notify.callmebot import CallMeBot

PKG = Path(__file__).resolve().parent.parent / "inbox_pulse"

LOG_METHODS = {"debug", "info", "warning", "warn", "error", "critical", "exception", "log"}
LOGGER_NAMES = {"log", "logger", "logging", "_log", "LOG"}
FORBIDDEN = {
    "subject", "sender", "sender_name", "sender_email", "sender_domain", "display_sender", "body",
    "summary", "reason", "snippet", "phone", "_phone", "callmebot_phone", "to_number", "_to",
    "meta_to_number", "message_id", "from_header", "email", "emails", "alert", "alerts", "verdict",
    "verdicts", "labels", "literal", "raw", "content", "text", "messages", "apikey", "_apikey",
    "api_key", "password", "imap_app_password", "token", "_token", "what_matters_to_me", "user",
}
EXC_NAMES = {"e", "exc", "err", "error", "ex", "exception"}
SAFE_WRAPPERS = {"type", "err_name", "safe_message"}
CONTENT_GATE = "content_debug"


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _is_log_call(node: ast.Call) -> bool:
    f = node.func
    if isinstance(f, ast.Attribute) and f.attr in LOG_METHODS:
        base = f.value
        name = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else ""
        return name in LOGGER_NAMES or name.endswith("logger") or name.endswith("log")
    return isinstance(f, ast.Name) and f.id == "print"


def _violations_in(node: ast.Call) -> list[str]:
    problems = []
    if isinstance(node.func, ast.Attribute) and node.func.attr == "exception":
        problems.append("log.exception() prints tracebacks (may contain content)")
    for kw in node.keywords:
        if kw.arg in ("exc_info", "stack_info"):
            problems.append(f"{kw.arg}= prints tracebacks")
    parents: dict[ast.AST, ast.AST] = {}
    roots = list(node.args) + [kw.value for kw in node.keywords]
    for root in roots:
        for parent in ast.walk(root):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        for sub in ast.walk(root):
            ident = sub.id if isinstance(sub, ast.Name) else sub.attr if isinstance(sub, ast.Attribute) else None
            if ident is None:
                continue
            if ident in FORBIDDEN:
                problems.append(f"uses '{ident}'")
            if isinstance(sub, ast.Name) and ident in EXC_NAMES:
                parent = parents.get(sub)
                wrapped = isinstance(parent, ast.Call) and _call_name(parent) in SAFE_WRAPPERS
                if not wrapped:
                    problems.append(f"logs exception '{ident}' directly (use err_name/safe_message)")
    return problems


def scan_source(source: str, filename: str = "<src>") -> list[str]:
    tree = ast.parse(source, filename)
    # the gate's own body is the one place allowed to print content
    exempt = {
        id(n)
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef) and fn.name == CONTENT_GATE
        for n in ast.walk(fn)
    }
    found = []
    for node in ast.walk(tree):
        if id(node) in exempt:
            continue
        if isinstance(node, ast.Call) and _call_name(node) != CONTENT_GATE and _is_log_call(node):
            for p in _violations_in(node):
                found.append(f"{filename}:{node.lineno}: {p}")
    return found


def test_no_log_call_contains_email_fields():
    problems = []
    for path in sorted(PKG.rglob("*.py")):
        problems += scan_source(path.read_text(encoding="utf-8"), str(path.relative_to(PKG.parent)))
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize(
    "bad",
    [
        "log.info('subj %s', email.subject)",
        "log.info(f'from {e.sender_email}')",
        "logger.debug('x %s', summary)",
        "print(alert.reason)",
        "log.error('failed: %s', exc)",
        "log.warning('failed', exc_info=True)",
        "log.exception('boom')",
        "logging.info('to %s', self._phone)",
        "log.info('%s', str(err))",
    ],
)
def test_scanner_catches_leaks(bad):
    assert scan_source(bad), bad


@pytest.mark.parametrize(
    "good",
    [
        "log.info('fetched %d', len(result))",
        "log.error('run failed (%s)', err_name(exc))",
        "log.error('%s', safe_message(exc))",
        "log.info('%s rate-limited', ep.label)",
        "content_debug(f'{email.subject}')",
    ],
)
def test_scanner_allows_safe_calls(good):
    assert scan_source(good) == []


# ---------------------------------------------------------------- runtime canary

CANARY = "CANARY7Q"
PHONE = "919999000111"


def canary_email(key: str, **kw) -> Email:
    return Email(
        key=key, uid=key, message_id=f"<{CANARY}-mid@x.com>", sender_name=f"{CANARY} Name",
        sender_email=f"{CANARY.lower()}-{key}@example.com", subject=f"{CANARY} subject {key}",
        body=f"{CANARY} body text secret", received=datetime(2026, 12, 25, tzinfo=timezone.utc), **kw,
    )


def llm_handler(request: httpx.Request) -> httpx.Response:
    model = json.loads(request.content)["model"]
    if model == "openai/gpt-oss-20b":
        return httpx.Response(429, headers={"retry-after": "999"}, text=f"{CANARY} in error body")
    if model == "qwen/qwen3.8-27b":
        return httpx.Response(500, text=f"{CANARY} server error")
    ids = re.findall(r'<email id="(e\d+)"', json.loads(request.content)["messages"][1]["content"])
    items = [{"id": i, "important": True, "score": 0.9, "reason": f"{CANARY} reason", "summary": f"{CANARY} summary"} for i in ids]
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(items)}}]})


def notify_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, text=f"{CANARY} {PHONE}")


@pytest.mark.parametrize("dry_run,env", [(False, {}), (True, {}), (True, {"DRY_RUN": "1", "LOG_LEVEL": "DEBUG", "GITHUB_ACTIONS": "true"})])
def test_full_run_leaks_nothing(tmp_path, caplog, capsys, monkeypatch, dry_run, env):
    for k, val in env.items():
        monkeypatch.setenv(k, val)
    logmod.setup_logging()
    caplog.set_level(logging.DEBUG)
    logmod.quiet_third_party()

    cfg = Config.model_validate({
        "what_matters_to_me": f"{CANARY} preferences",
        "rules": {"vip_senders": [f"{CANARY.lower()}-vip@example.com"]},
    })
    secrets = Secrets(imap_host="h", imap_user="u", imap_app_password="p", groq_api_key="gsk")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: llm_handler(r) if "callmebot" not in r.url.host else notify_handler(r)))
    classifier = Classifier(build_chain(cfg.llm, secrets), client, cfg.llm, sleep=lambda s: None)
    notifier = CallMeBot(PHONE, "APIKEY-" + CANARY, client, sleep=lambda s: None)
    emails = [canary_email("vip"), canary_email("a"), canary_email("b", list_unsubscribe=True)]

    code = m.run(cfg, now=datetime(2026, 12, 25, 12, tzinfo=timezone.utc), dry_run=dry_run,
                 state_path=str(tmp_path / "s.json"), fetch=lambda is_seen: FetchResult(emails=emails, path="generic"),
                 classifier=classifier, notifier=notifier)
    out = capsys.readouterr()
    everything = caplog.text + out.out + out.err
    assert CANARY not in everything and CANARY.lower() not in everything
    assert PHONE not in everything
    assert "fetched 3" in everything  # the counts line is still there
    if not dry_run:
        assert code == 1  # notifier failed, and said so without details
        assert (tmp_path / "s.json").exists() and CANARY not in (tmp_path / "s.json").read_text()

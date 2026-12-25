import logging

import pytest

from inbox_pulse import log


def test_httpx_held_at_warning(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    log.setup_logging()
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() == logging.WARNING


def test_debug_clamped_in_actions(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    log.setup_logging()
    assert logging.getLogger().level == logging.INFO


@pytest.mark.parametrize(
    "env,allowed",
    [
        ({"DRY_RUN": "1", "LOG_LEVEL": "DEBUG"}, True),
        ({"DRY_RUN": "1", "LOG_LEVEL": "INFO"}, False),
        ({"DRY_RUN": "0", "LOG_LEVEL": "DEBUG"}, False),
        ({"DRY_RUN": "1", "LOG_LEVEL": "DEBUG", "GITHUB_ACTIONS": "true"}, False),
    ],
)
def test_content_gate(monkeypatch, capsys, env, allowed):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    log.content_debug("CANARY-CONTENT")
    assert ("CANARY-CONTENT" in capsys.readouterr().err) is allowed


def test_err_name():
    assert log.err_name(ValueError("secret subject")) == "ValueError"

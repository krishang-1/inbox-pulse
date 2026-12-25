import socket
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

_ENV_VARS = (
    "INBOX_PULSE_CONFIG", "CONFIG_PATH", "STATE_PATH", "DRY_RUN", "LOG_LEVEL", "GITHUB_ACTIONS",
    "IMAP_HOST", "IMAP_USER", "IMAP_APP_PASSWORD", "IMAP_PORT", "GROQ_API_KEY", "OPENROUTER_API_KEY",
    "GEMINI_API_KEY", "CALLMEBOT_PHONE", "CALLMEBOT_APIKEY", "META_ACCESS_TOKEN", "META_PHONE_NUMBER_ID",
    "META_TO_NUMBER", "META_TEMPLATE_NAME", "META_TEMPLATE_LANG", "META_API_VERSION",
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any real socket connection in a test is a bug."""

    def guard(*args, **kwargs):
        raise RuntimeError("network access is disabled in tests")

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket.socket, "connect_ex", guard)
    monkeypatch.setattr(socket, "create_connection", guard)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def example_config_text() -> str:
    return (ROOT / "config.example.yaml").read_text(encoding="utf-8")

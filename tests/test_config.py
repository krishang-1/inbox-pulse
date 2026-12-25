from datetime import time
from zoneinfo import ZoneInfo

import pytest

from inbox_pulse import config as cfgmod
from inbox_pulse.config import ConfigError, load_config, load_dotenv, load_secrets


def test_zoneinfo_resolves_on_this_platform():
    # Windows has no system tz database; this needs the tzdata package.
    from datetime import datetime

    assert datetime(2026, 1, 1, tzinfo=ZoneInfo("Asia/Kolkata")).utcoffset().total_seconds() == 5.5 * 3600


def test_example_config_loads(tmp_path, example_config_text):
    p = tmp_path / "config.yaml"
    p.write_text(example_config_text, encoding="utf-8")
    cfg = load_config(p)
    assert cfg.lookback_hours == 24
    assert cfg.quiet_hours.enabled and cfg.quiet_hours.start == time(23, 0)
    assert cfg.llm.groq_models[0] == "openai/gpt-oss-20b"
    assert cfg.llm.allow_gemini_free is False
    assert cfg.notify.max_alerts_per_run == 5


def test_config_from_env_var_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("INBOX_PULSE_CONFIG", "what_matters_to_me: exams\ntimezone: Europe/London\n")
    cfg = load_config(tmp_path / "does-not-exist.yaml")
    assert cfg.timezone == "Europe/London"


def test_missing_config_is_clear_error(tmp_path):
    with pytest.raises(ConfigError, match="no config found"):
        load_config(tmp_path / "nope.yaml")


def test_lookback_must_cover_quiet_hours(monkeypatch):
    monkeypatch.setenv(
        "INBOX_PULSE_CONFIG",
        "what_matters_to_me: x\nlookback_hours: 8\nquiet_hours: {enabled: true, start: '23:00', end: '07:00'}\n",
    )
    with pytest.raises(ConfigError, match="lookback_hours"):
        load_config()


def test_lookback_exactly_quiet_plus_one_ok(monkeypatch):
    monkeypatch.setenv(
        "INBOX_PULSE_CONFIG",
        "what_matters_to_me: x\nlookback_hours: 9\nquiet_hours: {enabled: true, start: '23:00', end: '07:00'}\n",
    )
    assert load_config().quiet_hours.length_hours() == 8


def test_validation_error_does_not_echo_values(monkeypatch):
    monkeypatch.setenv(
        "INBOX_PULSE_CONFIG", "what_matters_to_me: x\nrules: {vip_senders: SECRET-VIP@example.com}\n"
    )
    with pytest.raises(ConfigError) as info:
        load_config()
    assert "SECRET-VIP" not in str(info.value)
    assert "rules.vip_senders" in str(info.value)


def test_unknown_key_rejected(monkeypatch):
    monkeypatch.setenv("INBOX_PULSE_CONFIG", "what_matters_to_me: x\nimap_password: oops\n")
    with pytest.raises(ConfigError, match="imap_password"):
        load_config()


def test_bad_timezone(monkeypatch):
    monkeypatch.setenv("INBOX_PULSE_CONFIG", "what_matters_to_me: x\ntimezone: Mars/Olympus\n")
    with pytest.raises(ConfigError, match="timezone"):
        load_config()


def test_rules_normalised(monkeypatch):
    monkeypatch.setenv(
        "INBOX_PULSE_CONFIG",
        "what_matters_to_me: x\nrules: {vip_senders: [' Boss@Corp.COM '], vip_domains: ['@Uni.edu']}\n",
    )
    cfg = load_config()
    assert cfg.rules.vip_senders == ["boss@corp.com"]
    assert cfg.rules.vip_domains == ["uni.edu"]


def _set_required(monkeypatch):
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("IMAP_USER", "me@example.com")
    monkeypatch.setenv("IMAP_APP_PASSWORD", "pw")
    monkeypatch.setenv("CALLMEBOT_PHONE", "911234567890")
    monkeypatch.setenv("CALLMEBOT_APIKEY", "42")


def test_secrets_from_env(monkeypatch):
    _set_required(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "gsk")
    monkeypatch.setenv("GEMINI_API_KEY", "")  # empty GitHub secret == unset
    s = load_secrets()
    assert s.imap_app_password.get_secret_value() == "pw"
    assert s.gemini_api_key is None
    assert "pw" not in repr(s)


def test_missing_secrets_named_not_valued(monkeypatch):
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    with pytest.raises(ConfigError) as info:
        load_secrets()
    assert "IMAP_USER" in str(info.value) and "CALLMEBOT_PHONE" in str(info.value)


def test_meta_provider_requires_meta_vars(monkeypatch):
    _set_required(monkeypatch)
    with pytest.raises(ConfigError, match="META_ACCESS_TOKEN"):
        load_secrets("meta_cloud")


def test_dotenv_does_not_override(monkeypatch, tmp_path):
    p = tmp_path / ".env"
    p.write_text('# c\nIMAP_HOST="imap.a.com"\nDRY_RUN=0\nexport LOG_LEVEL=DEBUG # trailing\n', encoding="utf-8")
    monkeypatch.setenv("DRY_RUN", "1")
    assert load_dotenv(p)
    import os

    assert os.environ["IMAP_HOST"] == "imap.a.com"
    assert os.environ["DRY_RUN"] == "1"
    assert os.environ["LOG_LEVEL"] == "DEBUG"
    for k in ("IMAP_HOST", "LOG_LEVEL"):
        monkeypatch.delenv(k)


def test_env_flag(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "1")
    assert cfgmod.env_flag("DRY_RUN")
    monkeypatch.setenv("DRY_RUN", "0")
    assert not cfgmod.env_flag("DRY_RUN")

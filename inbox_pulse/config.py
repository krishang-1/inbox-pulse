"""Configuration: non-secret settings from YAML, secrets from the environment.

Where the YAML comes from, in order:
  1. INBOX_PULSE_CONFIG env var holding the YAML text (GitHub Actions secret)
  2. the file at CONFIG_PATH (default: config.yaml)

Secrets are read only from the environment (a local .env file is loaded into
the environment first, without overriding variables that are already set).
"""

from __future__ import annotations

import math
import os
import re
from datetime import time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from .log import SafeError
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator


class ConfigError(SafeError):
    """Raised with a message that is safe to log (never contains config values)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QuietHours(_Strict):
    enabled: bool = False
    start: time = time(23, 0)
    end: time = time(7, 0)

    def length_hours(self) -> float:
        start = self.start.hour * 60 + self.start.minute
        end = self.end.hour * 60 + self.end.minute
        minutes = (end - start) % (24 * 60)
        return minutes / 60


def _lower_list(values: list[str]) -> list[str]:
    return [v.strip().lower() for v in values if v and v.strip()]


class Rules(_Strict):
    vip_senders: list[str] = Field(default_factory=list)
    vip_domains: list[str] = Field(default_factory=list)
    always_keywords: list[str] = Field(default_factory=list)
    known_contacts: list[str] = Field(default_factory=list)
    blocked_senders: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)
    skip_list_unsubscribe: bool = True
    noreply_patterns: list[str] = Field(
        default_factory=lambda: [
            "^no-?reply",
            "^do-?not-?reply",
            "^notifications?@",
            "^newsletters?@",
            "^marketing@",
            "^mailer-daemon@",
        ]
    )
    promo_keywords: list[str] = Field(default_factory=list)
    # Security signal: never auto-skipped, always judged by the LLM (fail-open = alert)
    security_keywords: list[str] = Field(
        default_factory=lambda: [
            "security alert", "new sign-in", "new login", "sign-in attempt", "password reset",
            "password changed", "2-step", "two-factor", "2fa", "personal access token", "api key",
            "api token", "access key", "recovery email", "unusual activity", "suspicious",
        ]
    )
    # Exact sender addresses that also count (not domains: notifications@github.com must not)
    security_senders: list[str] = Field(default_factory=lambda: ["no-reply@accounts.google.com", "noreply@github.com"])
    # One-time codes you asked for yourself: NOT a security signal, normal rules apply
    security_exclude_keywords: list[str] = Field(default_factory=lambda: ["verification code", "otp", "your code"])

    @field_validator(
        "vip_senders",
        "vip_domains",
        "always_keywords",
        "known_contacts",
        "blocked_senders",
        "blocked_domains",
        "promo_keywords",
        "security_keywords",
        "security_senders",
        "security_exclude_keywords",
        mode="after",
    )
    @classmethod
    def _normalise(cls, v: list[str]) -> list[str]:
        return _lower_list(v)

    @field_validator("vip_domains", "blocked_domains", mode="after")
    @classmethod
    def _strip_at(cls, v: list[str]) -> list[str]:
        return [d.lstrip("@") for d in v]

    @field_validator("noreply_patterns", mode="after")
    @classmethod
    def _valid_regex(cls, v: list[str]) -> list[str]:
        for pattern in v:
            try:
                re.compile(pattern)
            except re.error as exc:  # message names the pattern index only
                raise ValueError(f"invalid regex at position {v.index(pattern)}") from exc
        return v


class LLM(_Strict):
    groq_models: list[str] = Field(
        default_factory=lambda: ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"]
    )
    # Tried in order, only if OPENROUTER_API_KEY is set. Chosen 2026-12-25 from the
    # public https://openrouter.ai/api/v1/models list (":free" text models).
    openrouter_models: list[str] = Field(
        default_factory=lambda: [
            "google/gemma-4-31b-it:free",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "z-ai/glm-5.3:free",
        ]
    )
    gemini_model: str = "gemini-2.5-flash-lite"
    allow_gemini_free: bool = False
    batch_size: int = Field(default=8, ge=1, le=8)
    body_chars: int = Field(default=600, ge=50, le=4000)
    min_score: float = Field(default=0.0, ge=0.0, le=1.0)
    timeout_seconds: float = Field(default=30.0, gt=0)
    max_wait_seconds: float = Field(default=10.0, ge=0, description="wait for a 429 retry-after up to this long")
    stage_budget_seconds: float = Field(default=180.0, gt=0, description="total time allowed for LLM calls per run")

    @model_validator(mode="before")
    @classmethod
    def _legacy_openrouter_model(cls, data):
        """Accept the old single `openrouter_model:` key; it is tried first."""
        if isinstance(data, dict) and "openrouter_model" in data:
            data = dict(data)
            legacy = data.pop("openrouter_model")
            models = list(data.get("openrouter_models") or cls.model_fields["openrouter_models"].default_factory())
            if legacy:
                models = [str(legacy)] + [x for x in models if x != legacy]
            data["openrouter_models"] = models
        return data


class Notify(_Strict):
    provider: Literal["callmebot", "meta_cloud"] = "callmebot"
    max_alerts_per_run: int = Field(default=5, ge=1, le=20)


class Config(_Strict):
    timezone: str = "UTC"
    lookback_hours: int = Field(default=24, ge=1, le=24 * 7)
    max_emails_per_run: int = Field(default=40, ge=1, le=500)
    what_matters_to_me: str = Field(min_length=1)
    quiet_hours: QuietHours = Field(default_factory=QuietHours)
    rules: Rules = Field(default_factory=Rules)
    llm: LLM = Field(default_factory=LLM)
    notify: Notify = Field(default_factory=Notify)

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("unknown timezone (use an IANA name like Asia/Kolkata)") from exc
        return v

    @model_validator(mode="after")
    def _lookback_covers_quiet_hours(self) -> "Config":
        if self.quiet_hours.enabled:
            needed = self.quiet_hours.length_hours() + 1
            if self.lookback_hours < needed:
                raise ValueError(
                    f"lookback_hours must be >= quiet hours length + 1 ({math.ceil(needed)}) "
                    "so mail that arrives during quiet hours is still picked up"
                )
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class Secrets(BaseModel):
    """Secrets from the environment. SecretStr keeps them out of repr()/str()."""

    imap_host: str | None = None  # load_secrets() requires these unless require_imap=False
    imap_user: SecretStr | None = None
    imap_app_password: SecretStr | None = None
    imap_port: int = 993
    groq_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    callmebot_phone: SecretStr | None = None
    callmebot_apikey: SecretStr | None = None
    meta_access_token: SecretStr | None = None
    meta_phone_number_id: SecretStr | None = None
    meta_to_number: SecretStr | None = None
    meta_template_name: str = "inbox_pulse_alert"
    meta_template_lang: str = "en"
    meta_api_version: str = "v21.0"


REQUIRED_ENV = ("IMAP_HOST", "IMAP_USER", "IMAP_APP_PASSWORD")


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None  # unset GitHub secrets arrive as empty strings


def load_dotenv(path: str | os.PathLike[str] = ".env") -> bool:
    """Minimal .env loader: KEY=VALUE lines, # comments, optional quotes.

    Existing environment variables win, so `set DRY_RUN=1` beats the file.
    """
    p = Path(path)
    if not p.is_file():
        return False
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and key not in os.environ:
            os.environ[key] = value
    return True


def _safe_errors(exc: ValidationError) -> str:
    """Summarise a pydantic error by field path and type only (no input values)."""
    parts = []
    for item in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(x) for x in item.get("loc", ())) or "(root)"
        kind = item.get("type", "invalid")
        if kind == "value_error":  # raised by our own validators, whose messages hold no values
            kind = str(item.get("msg", kind)).removeprefix("Value error, ")
        parts.append(f"{loc}: {kind}")
    return "; ".join(parts)


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    text = _env("INBOX_PULSE_CONFIG")
    if text is None:
        p = Path(path or _env("CONFIG_PATH") or "config.yaml")
        if not p.is_file():
            raise ConfigError(
                "no config found: set INBOX_PULSE_CONFIG or create config.yaml from config.example.yaml"
            )
        text = p.read_text(encoding="utf-8-sig")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config is not valid YAML ({type(exc).__name__})") from None
    if not isinstance(data, dict):
        raise ConfigError("config must be a YAML mapping")
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"invalid config: {_safe_errors(exc)}") from None


def load_secrets(provider: str | None = "callmebot", require_imap: bool = True) -> Secrets:
    """provider=None (dry run) skips the notifier variables; require_imap=False (--test-notify) skips IMAP."""
    missing = [name for name in REQUIRED_ENV if require_imap and _env(name) is None]
    if provider == "callmebot":
        missing += [n for n in ("CALLMEBOT_PHONE", "CALLMEBOT_APIKEY") if _env(n) is None]
    elif provider == "meta_cloud":
        missing += [n for n in ("META_ACCESS_TOKEN", "META_PHONE_NUMBER_ID", "META_TO_NUMBER") if _env(n) is None]
    if missing:
        raise ConfigError("missing environment variables: " + ", ".join(missing))

    data = {field: _env(field.upper()) for field in Secrets.model_fields}
    data = {k: v for k, v in data.items() if v is not None}
    try:
        return Secrets.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"invalid environment: {_safe_errors(exc)}") from None


def env_flag(name: str) -> bool:
    return (_env(name) or "").lower() in {"1", "true", "yes", "on"}

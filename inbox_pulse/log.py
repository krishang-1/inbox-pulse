"""Logging that is safe for PUBLIC GitHub Actions logs.

Rules (enforced by tests/test_log_safety.py):
  * Normal log calls carry counts, provider/model names and exception TYPE names only.
  * Email content (sender, subject, body, summary, reason) and phone numbers may
    only go through `content_debug()`, which prints nothing unless the run is
    local (not GitHub Actions), DRY_RUN=1 and LOG_LEVEL=DEBUG.
  * httpx/httpcore are held at WARNING: at INFO httpx logs full request URLs,
    and CallMeBot puts the phone number and API key in the URL.
"""

from __future__ import annotations

import logging
import os
import sys

LOGGER_NAME = "inbox_pulse"
_NOISY = ("httpx", "httpcore", "hpack", "urllib3")


def get_logger(name: str | None = None) -> logging.Logger:
    return logging.getLogger(LOGGER_NAME if not name else f"{LOGGER_NAME}.{name}")


def in_github_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def content_allowed() -> bool:
    """True only for a local dry run with debug logging."""
    if in_github_actions():
        return False
    dry = os.environ.get("DRY_RUN", "").strip().lower() in {"1", "true", "yes", "on"}
    debug = os.environ.get("LOG_LEVEL", "").strip().upper() == "DEBUG"
    return dry and debug


def setup_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = getattr(logging, level_name, logging.INFO)
    if in_github_actions() and level < logging.INFO:
        level = logging.INFO  # DEBUG output has no business in public logs
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(level)
    quiet_third_party()


def quiet_third_party() -> None:
    for name in _NOISY:
        logging.getLogger(name).setLevel(logging.WARNING)


def content_debug(text: str) -> None:
    """The ONLY sanctioned way to print email content. Local dry-run debug only."""
    if content_allowed():
        print(text, file=sys.stderr)


class SafeError(Exception):
    """Base for our own exceptions whose first argument is written to be safe to log."""


def err_name(exc: BaseException) -> str:
    """Exception type only: messages from IMAP/HTTP/pydantic can echo content or URLs."""
    return type(exc).__name__


def safe_message(exc: BaseException) -> str:
    """Our SafeError messages as-is; anything else reduced to its type name."""
    if isinstance(exc, SafeError) and exc.args:
        return str(exc.args[0])
    return err_name(exc)

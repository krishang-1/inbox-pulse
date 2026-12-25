"""Notifier interface and WhatsApp message formatting."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

from ..log import err_name, get_logger

log = get_logger("notify")

COMBINED_LIMIT = 1500  # CallMeBot sends text in a GET URL; keep it comfortably short
_WS = re.compile(r"\s+")


class NotifyError(Exception):
    """Delivery failed. Message is safe to log (status codes only)."""


@dataclass(frozen=True)
class Alert:
    key: str
    sender: str
    subject: str
    summary: str
    reason: str


def clean(text: str, limit: int, strip_chars: str = "") -> str:
    text = _WS.sub(" ", text or "").strip()
    for ch in strip_chars:
        text = text.replace(ch, "")
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def format_alert(a: Alert) -> str:
    sender = clean(a.sender, 80, "*") or "(unknown sender)"
    subject = clean(a.subject, 200, "*") or "(no subject)"
    summary = clean(a.summary, 300)
    reason = clean(a.reason, 120, "_")
    lines = [f"📧 *Important* — {sender}", f"*{subject}*"]
    if summary:
        lines.append(summary)
    if reason:
        lines.append(f"_why: {reason}_")
    return "\n".join(lines)


def format_combined(alerts: list[Alert], limit: int = COMBINED_LIMIT) -> str:
    text = f"📧 *{len(alerts)} important emails*"
    reserve = len(f"\n\n…and {len(alerts)} more")
    for i, a in enumerate(alerts, start=1):
        item = f"\n\n{i}. *{clean(a.sender, 60, '*') or '(unknown)'}* — {clean(a.subject, 120, '*') or '(no subject)'}"
        summary = clean(a.summary, 160)
        if summary:
            item += f"\n{summary}"
        is_last = i == len(alerts)
        if len(text) + len(item) + (0 if is_last else reserve) > limit:
            text += f"\n\n…and {len(alerts) - i + 1} more"
            break
        text += item
    return text


def group_alerts(alerts: list[Alert], cap: int) -> list[list[Alert]]:
    """Up to `cap` alerts are sent one by one; more than that become ONE combined message."""
    if not alerts:
        return []
    if len(alerts) <= cap:
        return [[a] for a in alerts]
    return [list(alerts)]


class Notifier(ABC):
    name = "notifier"

    @abstractmethod
    def send_text(self, text: str) -> None:
        """Send one WhatsApp text message or raise NotifyError."""

    def send_group(self, group: list[Alert]) -> None:
        text = format_alert(group[0]) if len(group) == 1 else format_combined(group)
        self.send_text(text)

    def deliver(self, alerts: list[Alert], cap: int) -> tuple[list[Alert], list[Alert]]:
        delivered: list[Alert] = []
        failed: list[Alert] = []
        for group in group_alerts(alerts, cap):
            try:
                self.send_group(group)
            except NotifyError as exc:
                log.warning("%s delivery failed (%s)", self.name, exc.args[0] if exc.args else "error")
                failed.extend(group)
            except Exception as exc:  # never let a notifier crash the run
                log.warning("%s delivery failed (%s)", self.name, err_name(exc))
                failed.extend(group)
            else:
                delivered.extend(group)
        return delivered, failed

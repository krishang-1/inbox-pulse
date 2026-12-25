"""Official WhatsApp Cloud API using an approved *utility* template (optional, paid).

Business-initiated messages must use a pre-approved template. Create one with
four body parameters, for example:

    📧 Important — {{1}}
    *{{2}}*
    {{3}}
    why: {{4}}

Meta rejects template parameters containing newlines or tabs, or with more
than 4 consecutive spaces, so every parameter is sanitised.
"""

from __future__ import annotations

import re

import httpx

from ..log import err_name
from .base import Alert, Notifier, NotifyError

PARAM_LIMIT = 200
_CTRL = re.compile(r"[\r\n\t\v\f]+")
_SPACES = re.compile(r" {4,}")


def sanitize_param(text: str, limit: int = PARAM_LIMIT) -> str:
    text = _CTRL.sub(" ", text or "")
    text = _SPACES.sub(" ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or "-"  # empty parameters are rejected


class MetaCloud(Notifier):
    name = "meta_cloud"

    def __init__(
        self,
        token: str,
        phone_number_id: str,
        to_number: str,
        template: str,
        language: str,
        api_version: str,
        client: httpx.Client,
    ):
        self._token = token
        self._url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
        self._to = to_number.strip().lstrip("+").replace(" ", "")
        self._template = template
        self._lang = language
        self._client = client

    @staticmethod
    def params_for(group: list[Alert]) -> list[str]:
        if len(group) == 1:
            a = group[0]
            values = [a.sender, a.subject, a.summary, a.reason]
        else:
            values = [
                f"{len(group)} important emails",
                "; ".join(a.subject for a in group),
                "; ".join(a.sender for a in group),
                "combined alert",
            ]
        return [sanitize_param(v) for v in values]

    def payload(self, group: list[Alert]) -> dict:
        return {
            "messaging_product": "whatsapp",
            "to": self._to,
            "type": "template",
            "template": {
                "name": self._template,
                "language": {"code": self._lang},
                "components": [
                    {"type": "body", "parameters": [{"type": "text", "text": p} for p in self.params_for(group)]}
                ],
            },
        }

    def send_group(self, group: list[Alert]) -> None:
        try:
            resp = self._client.post(
                self._url, json=self.payload(group), headers={"Authorization": f"Bearer {self._token}"}, timeout=30
            )
        except httpx.HTTPError as exc:
            raise NotifyError(err_name(exc)) from None
        if resp.status_code >= 400:
            raise NotifyError(f"http {resp.status_code}")

    def send_text(self, text: str) -> None:  # pragma: no cover - templates only
        raise NotifyError("meta_cloud sends templates only")

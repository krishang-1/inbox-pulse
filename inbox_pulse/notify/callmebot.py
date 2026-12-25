"""CallMeBot WhatsApp API: free, personal use, sends only to your own number.

The phone number and API key travel in the URL query string, which is why
httpx's request logging is held at WARNING (see log.py).
"""

from __future__ import annotations

import time
from typing import Callable

import httpx

from ..log import err_name
from .base import Notifier, NotifyError

API_URL = "https://api.callmebot.com/whatsapp.php"


class CallMeBot(Notifier):
    name = "callmebot"

    def __init__(
        self,
        phone: str,
        apikey: str,
        client: httpx.Client,
        *,
        gap_seconds: float = 3.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        digits = phone.strip().replace(" ", "")
        self._phone = digits if digits.startswith("+") else "+" + digits
        self._apikey = apikey.strip()
        self._client = client
        self._gap = gap_seconds
        self._sleep = sleep
        self._sent = 0

    def send_text(self, text: str) -> None:
        if self._sent:
            self._sleep(self._gap)  # CallMeBot asks for spacing between messages
        try:
            resp = self._client.get(
                API_URL, params={"phone": self._phone, "text": text, "apikey": self._apikey}, timeout=30
            )
        except httpx.HTTPError as exc:
            raise NotifyError(err_name(exc)) from None
        self._sent += 1
        if resp.status_code >= 400:
            raise NotifyError(f"http {resp.status_code}")
        body = resp.text.lower()
        if "apikey" in body and "invalid" in body:
            raise NotifyError("invalid apikey")

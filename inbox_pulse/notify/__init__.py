from __future__ import annotations

import httpx

from ..config import Config, Secrets
from .base import Alert, Notifier, NotifyError
from .callmebot import CallMeBot
from .meta_cloud import MetaCloud

__all__ = ["Alert", "Notifier", "NotifyError", "build_notifier"]


def build_notifier(cfg: Config, secrets: Secrets, client: httpx.Client) -> Notifier:
    if cfg.notify.provider == "meta_cloud":
        assert secrets.meta_access_token and secrets.meta_phone_number_id and secrets.meta_to_number
        return MetaCloud(
            secrets.meta_access_token.get_secret_value(),
            secrets.meta_phone_number_id.get_secret_value(),
            secrets.meta_to_number.get_secret_value(),
            secrets.meta_template_name,
            secrets.meta_template_lang,
            secrets.meta_api_version,
            client,
        )
    assert secrets.callmebot_phone and secrets.callmebot_apikey
    return CallMeBot(secrets.callmebot_phone.get_secret_value(), secrets.callmebot_apikey.get_secret_value(), client)

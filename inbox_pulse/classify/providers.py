"""OpenAI-compatible chat calls with an ordered fallback chain.

Chain: Groq models (config order) -> OpenRouter (if key) -> Gemini (if key AND
allow_gemini_free). Per endpoint:
  * 429: if retry-after <= max_wait, wait and retry once; otherwise cool the
    endpoint down for retry-after seconds (rest of the run for daily limits)
    and move on.
  * 404 / model_not_found / decommissioned: skip that model for the run.
  * 401 / 403: skip every model of that provider for the run.
  * other errors / timeouts: move on.
  * reply not valid JSON: retry once on the same endpoint, then move on.
If every endpoint fails a batch, its emails are returned unclassified; the
caller fails open.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Callable

import httpx

from ..config import LLM, Secrets
from ..log import SafeError, err_name, get_logger, safe_message
from ..mail.parse import Email
from .prompt import RETRY_NOTE, ParseError, Verdict, build_messages, parse_verdicts

log = get_logger("llm")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
MAX_TOKENS = 2500
DEFAULT_COOLDOWN = 60.0


class RateLimited(Exception):
    def __init__(self, retry_after: float | None):
        super().__init__("rate limited")
        self.retry_after = retry_after


class ModelGone(Exception):
    pass


class AuthFailed(Exception):
    pass


class ProviderError(SafeError):
    pass


@dataclass
class Endpoint:
    provider: str
    model: str
    url: str
    api_key: str = field(repr=False)
    headers: dict[str, str] = field(default_factory=dict)
    dead: bool = False
    cooldown_until: float = 0.0

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


def build_chain(llm: LLM, secrets: Secrets) -> list[Endpoint]:
    chain: list[Endpoint] = []
    if secrets.groq_api_key:
        key = secrets.groq_api_key.get_secret_value()
        chain += [Endpoint("groq", m, GROQ_URL, key) for m in llm.groq_models]
    if secrets.openrouter_api_key and llm.openrouter_model:
        chain.append(
            Endpoint(
                "openrouter", llm.openrouter_model, OPENROUTER_URL,
                secrets.openrouter_api_key.get_secret_value(), {"X-Title": "inbox-pulse"},
            )
        )
    if secrets.gemini_api_key and llm.allow_gemini_free and llm.gemini_model:
        # key goes in the Authorization header, never in the URL
        chain.append(Endpoint("gemini", llm.gemini_model, GEMINI_URL, secrets.gemini_api_key.get_secret_value()))
    return chain


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError, IndexError):
        return None


_GONE_MARKERS = ("model_not_found", "decommissioned", "does not exist", "not found", "no endpoints found")


@dataclass
class Stats:
    calls: int = 0
    rate_limited: int = 0
    errors: int = 0
    parse_failures: int = 0
    batches_ok: int = 0
    batches_failed: int = 0


class Classifier:
    def __init__(
        self,
        chain: list[Endpoint],
        client: httpx.Client,
        llm: LLM,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.chain = chain
        self.client = client
        self.llm = llm
        self.sleep = sleep
        self.clock = clock
        self.dead_providers: set[str] = set()
        self.stats = Stats()
        self._deadline = 0.0
        self.last_label = ""

    # --- one HTTP call ---
    def _call(self, ep: Endpoint, messages: list[dict]) -> str:
        self.stats.calls += 1
        headers = {"Authorization": f"Bearer {ep.api_key}", **ep.headers}
        body = {"model": ep.model, "messages": messages, "temperature": 0, "max_tokens": MAX_TOKENS}
        try:
            resp = self.client.post(ep.url, json=body, headers=headers, timeout=self.llm.timeout_seconds)
        except httpx.HTTPError as exc:
            raise ProviderError(err_name(exc)) from None
        status = resp.status_code
        if status == 429:
            raise RateLimited(parse_retry_after(resp.headers.get("retry-after")))
        if status in (401, 403):
            raise AuthFailed(str(status))
        if status == 404:
            raise ModelGone(str(status))
        if status >= 400:
            text = resp.text[:2000].lower()
            if status == 400 and any(m in text for m in _GONE_MARKERS):
                raise ModelGone(str(status))
            raise ProviderError(str(status))
        try:
            data = resp.json()
            content = data["choices"][0]["message"].get("content")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ParseError("unexpected response shape") from None
        return content or ""

    def _available(self, ep: Endpoint) -> bool:
        return not ep.dead and ep.provider not in self.dead_providers and ep.cooldown_until <= self.clock()

    def _time_left(self) -> float:
        return self._deadline - self.clock()

    # --- one batch through the chain ---
    def classify_batch(self, emails: list[Email], what_matters: str) -> dict[str, Verdict] | None:
        messages, ids = build_messages(emails, what_matters, self.llm.body_chars)
        expected = list(ids)
        for ep in self.chain:
            if not self._available(ep):
                continue
            msgs = messages
            waited = parsed_retry = False
            while self._time_left() > 0:
                try:
                    text = self._call(ep, msgs)
                    verdicts = parse_verdicts(text, expected)
                except RateLimited as rl:
                    self.stats.rate_limited += 1
                    wait = rl.retry_after
                    if not waited and wait is not None and wait <= self.llm.max_wait_seconds and wait < self._time_left():
                        waited = True
                        self.sleep(wait)
                        continue
                    ep.cooldown_until = self.clock() + (wait if wait is not None else DEFAULT_COOLDOWN)
                    log.info("%s rate-limited, trying next", ep.label)
                    break
                except ModelGone:
                    ep.dead = True
                    log.info("%s unavailable (model not found), trying next", ep.label)
                    break
                except AuthFailed:
                    self.dead_providers.add(ep.provider)
                    log.warning("%s rejected the API key, skipping provider", ep.provider)
                    break
                except ProviderError as exc:
                    self.stats.errors += 1
                    log.info("%s error (%s), trying next", ep.label, safe_message(exc))
                    break
                except ParseError:
                    self.stats.parse_failures += 1
                    if parsed_retry:
                        log.info("%s gave invalid JSON twice, trying next", ep.label)
                        break
                    parsed_retry = True
                    msgs = messages + [{"role": "user", "content": RETRY_NOTE.format(ids=", ".join(expected))}]
                    continue
                self.last_label = ep.label
                return {ids[i].key: v for i, v in verdicts.items()}
        return None

    def classify(self, emails: list[Email], what_matters: str) -> dict[str, Verdict]:
        """Classify in batches. Emails missing from the result are unclassified."""
        self._deadline = self.clock() + self.llm.stage_budget_seconds
        out: dict[str, Verdict] = {}
        size = self.llm.batch_size
        for start in range(0, len(emails), size):
            batch = emails[start : start + size]
            if self._time_left() <= 0 or not any(self._available(ep) for ep in self.chain):
                self.stats.batches_failed += 1
                continue
            result = self.classify_batch(batch, what_matters)
            batch_no = start // size + 1
            if result is None:
                self.stats.batches_failed += 1
                log.debug("batch %d (%d emails): no provider answered", batch_no, len(batch))
            else:
                self.stats.batches_ok += 1
                log.debug("batch %d (%d emails) answered by %s", batch_no, len(batch), self.last_label)
                out.update(result)
        return out

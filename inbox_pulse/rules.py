"""Deterministic first pass. Cheap, predictable, and never calls the network.

Order (first match wins):
  1. blocked_senders / blocked_domains                         -> skip
  2. vip_senders (exact address)                               -> alert
  3. SECURITY SIGNAL: subject has a security keyword, or the
     sender is a security_sender_domain (unless the subject is a
     one-time code you asked for, e.g. "verification code")    -> llm (never auto-skipped;
                                                                   alert if the LLM is down)
  4. bulk signals: List-Unsubscribe, Precedence: bulk/list/junk,
     Auto-Submitted, noreply patterns, promo keywords:
       from a vip_domain                                       -> llm (a newsletter from your
                                                                   college is not automatically urgent)
       otherwise                                               -> skip
  5. vip_domains                                               -> alert
  6. always_keywords in subject                                -> alert
  7. everything else                                           -> llm ("uncertain")
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .config import Rules
from .mail.parse import Email

Verdict = Literal["alert", "skip", "llm"]
_BULK_PRECEDENCE = {"bulk", "list", "junk"}


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    rule: str  # a rule NAME, safe to log; never the matched value

    @property
    def security(self) -> bool:
        return self.rule == "security"


def _domain_matches(domain: str, domains: list[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in domains)


def _keyword_hit(text: str, keywords: list[str]) -> bool:
    lowered = text.lower()
    for kw in keywords:
        if not kw:
            continue
        # word-boundary match for plain words, substring for phrases with symbols
        if re.fullmatch(r"[\w ]+", kw):
            if re.search(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", lowered):
                return True
        elif kw in lowered:
            return True
    return False


def is_security_signal(email: Email, rules: Rules) -> bool:
    if _keyword_hit(email.subject, rules.security_exclude_keywords):
        return False  # one-time codes you requested yourself
    return _keyword_hit(email.subject, rules.security_keywords) or _domain_matches(
        email.sender_domain, rules.security_sender_domains
    )


def bulk_signal(email: Email, rules: Rules) -> str | None:
    """Name of the first bulk signal present, or None."""
    if rules.skip_list_unsubscribe and email.list_unsubscribe:
        return "list_unsubscribe"
    if email.precedence in _BULK_PRECEDENCE:
        return "bulk_precedence"
    if email.auto_submitted and email.auto_submitted != "no":
        return "auto_submitted"
    if any(re.search(p, email.sender_email, re.IGNORECASE) for p in rules.noreply_patterns):
        return "noreply"
    if _keyword_hit(email.subject, rules.promo_keywords):
        return "promo_keyword"
    return None


def decide(email: Email, rules: Rules) -> Decision:
    sender, domain = email.sender_email, email.sender_domain

    if sender in rules.blocked_senders or _domain_matches(domain, rules.blocked_domains):
        return Decision("skip", "blocked")

    if sender in rules.vip_senders:
        return Decision("alert", "vip_sender")

    if is_security_signal(email, rules):
        return Decision("llm", "security")

    vip_domain = _domain_matches(domain, rules.vip_domains)
    bulk = bulk_signal(email, rules)
    if bulk:
        return Decision("llm", "vip_domain_bulk") if vip_domain else Decision("skip", bulk)

    if vip_domain:
        return Decision("alert", "vip_domain")

    if _keyword_hit(email.subject, rules.always_keywords):
        return Decision("alert", "keyword")

    return Decision("llm", "uncertain")


def is_known_contact(email: Email, rules: Rules) -> bool:
    """Used only when every LLM provider failed (fail-open)."""
    return (
        email.sender_email in rules.vip_senders
        or _domain_matches(email.sender_domain, rules.vip_domains)
        or email.sender_email in rules.known_contacts
        or email.gmail_important
    )

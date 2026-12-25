"""Deterministic first pass. Cheap, predictable, and never calls the network.

Order (first match wins):
  1. blocked_senders / blocked_domains          -> skip
  2. vip_senders / vip_domains                  -> alert
  3. bulk signals: List-Unsubscribe, Precedence: bulk/list/junk,
     Auto-Submitted, noreply patterns, promo keywords in subject -> skip
  4. always_keywords in subject                 -> alert
  5. everything else                            -> llm ("uncertain")

VIPs beat bulk signals (a VIP's mailing list still alerts); bulk beats keywords
(so "URGENT: 50% off" from a store does not alert).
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


def decide(email: Email, rules: Rules) -> Decision:
    sender, domain, subject = email.sender_email, email.sender_domain, email.subject

    if sender in rules.blocked_senders or _domain_matches(domain, rules.blocked_domains):
        return Decision("skip", "blocked")

    if sender in rules.vip_senders:
        return Decision("alert", "vip_sender")
    if _domain_matches(domain, rules.vip_domains):
        return Decision("alert", "vip_domain")

    if rules.skip_list_unsubscribe and email.list_unsubscribe:
        return Decision("skip", "list_unsubscribe")
    if email.precedence in _BULK_PRECEDENCE:
        return Decision("skip", "bulk_precedence")
    if email.auto_submitted and email.auto_submitted != "no":
        return Decision("skip", "auto_submitted")
    if any(re.search(p, sender, re.IGNORECASE) for p in rules.noreply_patterns):
        return Decision("skip", "noreply")
    if _keyword_hit(subject, rules.promo_keywords):
        return Decision("skip", "promo_keyword")

    if _keyword_hit(subject, rules.always_keywords):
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

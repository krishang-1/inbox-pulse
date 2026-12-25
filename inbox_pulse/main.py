"""One run: fetch -> rules -> LLM -> notify -> save state, then exit.

    python -m inbox_pulse.main

Env: DRY_RUN=1 (decide and print, send nothing, save nothing),
     LOG_LEVEL=DEBUG (with DRY_RUN, locally only: show senders/subjects).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

import httpx

from .classify.prompt import MAX_SUMMARY_WORDS
from .classify.providers import Classifier, build_chain
from .config import Config, ConfigError, QuietHours, Secrets, env_flag, load_config, load_dotenv, load_secrets
from .log import content_allowed, content_debug, err_name, get_logger, setup_logging
from .mail.imap import FetchResult, ImapError, fetch_new_mail
from .mail.parse import Email
from .notify import Alert, Notifier, NotifyError, build_notifier
from .notify.base import format_alert
from .rules import decide, is_known_contact
from .state import State

log = get_logger("main")

RULE_REASONS = {
    "vip_sender": "VIP sender",
    "vip_domain": "VIP domain",
    "keyword": "keyword in subject",
}
_SAFE_EXCEPTIONS = (ConfigError, ImapError, NotifyError)


def safe_message(exc: BaseException) -> str:
    """Our own exceptions carry safe messages; anything else is reduced to its type."""
    if isinstance(exc, _SAFE_EXCEPTIONS) and exc.args:
        return str(exc.args[0])
    return err_name(exc)


def in_quiet_hours(now_local: datetime, quiet: QuietHours) -> bool:
    if not quiet.enabled or quiet.start == quiet.end:
        return False
    t = now_local.time().replace(tzinfo=None)
    if quiet.start < quiet.end:
        return quiet.start <= t < quiet.end
    return t >= quiet.start or t < quiet.end  # wraps past midnight


def snippet(text: str, words: int = MAX_SUMMARY_WORDS) -> str:
    parts = text.split()
    out = " ".join(parts[:words])
    return out + ("…" if len(parts) > words else "")


@dataclass
class Outcome:
    email: Email
    action: str  # alert | skip | not_important | unclassified
    source: str  # rule name, "llm", "fail_open", "retry"
    alert: Alert | None = None
    score: float | None = None


@dataclass
class Report:
    fetched: int = 0
    deferred: int = 0
    rule_alert: int = 0
    rule_skip: int = 0
    to_llm: int = 0
    llm_important: int = 0
    llm_not: int = 0
    fail_open: int = 0
    unclassified: int = 0
    retries: int = 0
    sent: int = 0
    failed: int = 0
    outcomes: list[Outcome] = field(default_factory=list)

    def summary_line(self) -> str:
        return (
            f"fetched {self.fetched} (deferred {self.deferred}), "
            f"rules: {self.rule_alert} alert / {self.rule_skip} skip / {self.to_llm} llm, "
            f"llm: {self.llm_important} important / {self.llm_not} not / {self.unclassified} unclassified, "
            f"fail-open {self.fail_open}, retries {self.retries}, sent {self.sent}, failed {self.failed}"
        )


def _alert(email: Email, summary: str, reason: str) -> Alert:
    return Alert(key=email.key, sender=email.display_sender, subject=email.subject, summary=summary, reason=reason)


def decide_all(
    emails: list[Email], cfg: Config, state: State, classifier: Classifier | None, report: Report
) -> list[Outcome]:
    outcomes: list[Outcome] = []
    uncertain: list[Email] = []
    for email in emails:
        if state.is_pending(email.key):  # important last run, delivery failed
            report.retries += 1
            outcomes.append(Outcome(email, "alert", "retry", _alert(email, snippet(email.body), "important (resend)")))
            continue
        d = decide(email, cfg.rules)
        if d.verdict == "alert":
            report.rule_alert += 1
            reason = RULE_REASONS.get(d.rule, d.rule)
            outcomes.append(Outcome(email, "alert", d.rule, _alert(email, snippet(email.body), reason)))
        elif d.verdict == "skip":
            report.rule_skip += 1
            outcomes.append(Outcome(email, "skip", d.rule))
        else:
            uncertain.append(email)

    report.to_llm = len(uncertain)
    verdicts = classifier.classify(uncertain, cfg.what_matters_to_me) if (uncertain and classifier) else {}
    for email in uncertain:
        v = verdicts.get(email.key)
        if v is None:
            if is_known_contact(email, cfg.rules):
                report.fail_open += 1
                alert = _alert(email, snippet(email.body), "LLM unavailable; known contact")
                outcomes.append(Outcome(email, "alert", "fail_open", alert))
            else:
                report.unclassified += 1
                outcomes.append(Outcome(email, "unclassified", "fail_open"))
        elif v.important and v.score >= cfg.llm.min_score:
            report.llm_important += 1
            alert = _alert(email, v.summary or snippet(email.body), v.reason or "LLM: important")
            outcomes.append(Outcome(email, "alert", "llm", alert, v.score))
        else:
            report.llm_not += 1
            outcomes.append(Outcome(email, "not_important", "llm", score=v.score))
    return outcomes


def print_dry_run(report: Report, path: str) -> None:
    show = content_allowed()
    print(f"DRY RUN: nothing sent, state not saved. imap path: {path}")
    if not show:
        print("(set LOG_LEVEL=DEBUG locally to see senders and subjects)")
    for n, o in enumerate(report.outcomes, start=1):
        score = f" score={o.score:.2f}" if o.score is not None else ""
        print(f"#{n:<3} {o.action:<14} via {o.source}{score}")
        if o.alert:
            content_debug("\n".join("     " + line for line in format_alert(o.alert).splitlines()))
        else:
            content_debug(f"     from: {o.email.display_sender} | subject: {o.email.subject}")
    print(report.summary_line())


def run(
    cfg: Config,
    *,
    now: datetime,
    dry_run: bool,
    state_path: str,
    fetch: Callable[[Callable[[str], bool]], FetchResult],
    classifier: Classifier | None,
    notifier: Notifier | None,
) -> int:
    state = State.load(state_path)
    state.prune(now)
    report = Report()

    result = fetch(state.is_seen)
    content_debug(f"imap path used: {result.path}")
    report.fetched = len(result.emails)
    report.deferred = result.deferred

    report.outcomes = decide_all(result.emails, cfg, state, classifier, report)
    if classifier is not None:
        s = classifier.stats
        log.info(
            "llm calls %d, rate-limited %d, errors %d, bad json %d, batches ok %d / failed %d",
            s.calls, s.rate_limited, s.errors, s.parse_failures, s.batches_ok, s.batches_failed,
        )

    if dry_run:
        print_dry_run(report, result.path)
        return 0

    alerts = [o.alert for o in report.outcomes if o.alert is not None]
    delivered: list[Alert] = []
    failed: list[Alert] = []
    if alerts and notifier is not None:
        delivered, failed = notifier.deliver(alerts, cfg.notify.max_alerts_per_run)
    report.sent, report.failed = len(delivered), len(failed)
    failed_keys = {a.key for a in failed}

    for o in report.outcomes:
        if o.action == "unclassified":
            continue  # fail open: leave for the next run
        if o.email.key in failed_keys:
            state.mark_pending(o.email.key, now)
        else:
            state.mark_seen(o.email.key, now)
    state.save(state_path)

    log.info("%s", report.summary_line())
    return 1 if failed else 0


def main() -> int:
    load_dotenv(os.environ.get("ENV_FILE", ".env"))
    setup_logging()
    dry_run = env_flag("DRY_RUN")
    try:
        cfg = load_config()
        secrets: Secrets = load_secrets(None if dry_run else cfg.notify.provider)
    except ConfigError as exc:
        log.error("%s", safe_message(exc))
        return 2

    now = datetime.now(cfg.tz)
    if in_quiet_hours(now, cfg.quiet_hours):
        if not dry_run:
            log.info("quiet hours: not checking mail this run")
            return 0
        print("Note: it is quiet hours now; a real run would skip. Continuing because DRY_RUN=1.")

    state_path = os.environ.get("STATE_PATH") or "state/state.json"
    with httpx.Client(follow_redirects=False) as client:
        chain = build_chain(cfg.llm, secrets)
        if not chain:
            log.warning("no LLM provider configured (set GROQ_API_KEY); uncertain mail will fail open")
        classifier = Classifier(chain, client, cfg.llm) if chain else None
        notifier = None if dry_run else build_notifier(cfg, secrets, client)

        def fetch(is_seen: Callable[[str], bool]) -> FetchResult:
            return fetch_new_mail(
                host=secrets.imap_host,
                port=secrets.imap_port,
                user=secrets.imap_user.get_secret_value(),
                password=secrets.imap_app_password.get_secret_value(),
                lookback_hours=cfg.lookback_hours,
                max_emails=cfg.max_emails_per_run,
                is_seen=is_seen,
                now=now,
            )

        try:
            return run(
                cfg, now=now, dry_run=dry_run, state_path=state_path,
                fetch=fetch, classifier=classifier, notifier=notifier,
            )
        except ImapError as exc:
            log.error("imap: %s", safe_message(exc))
            return 1
        except Exception as exc:
            log.error("run failed (%s)", err_name(exc))
            if content_allowed():
                raise  # local debug: show the traceback
            return 1


if __name__ == "__main__":
    sys.exit(main())

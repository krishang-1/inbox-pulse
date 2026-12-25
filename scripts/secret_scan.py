"""Pre-push secret scan for this repository. Stdlib only.

    python scripts\\secret_scan.py            (from the repo root, cmd.exe)
    python scripts/secret_scan.py --repo PATH

Checks:
  1. Tracked files must not include .env, config.yaml or anything under state/
     (and those paths must be git-ignored).
  2. Every added line in `git log -p --all`, plus every commit message, is
     scanned for: Groq keys (gsk_...), OpenRouter keys (sk-or-...), apikey=...,
     Google API keys (AIza...), 16-letter app passwords next to PASSWORD, and
     Indian phone numbers (+91..., or 91XXXXXXXXXX as CallMeBot uses).
  3. Your IMAP_USER value (read from .env or the environment at scan time) is
     searched for in history and in commit author/committer emails.

Findings are reported as pattern + file + commit only. Matched values are
NEVER printed. Exit code: 0 clean, 1 findings, 2 could not run.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("groq api key", re.compile(r"gsk_[A-Za-z0-9]{20,}")),
    ("openrouter api key", re.compile(r"sk-or-(?:v1-)?[A-Za-z0-9]{20,}")),
    # CallMeBot keys are numeric; also catch long token-like values. Not `apikey = apikey.strip()`.
    ("apikey= value", re.compile(r"(?i)apikey\s*=\s*['\"]?(\d{4,}|[A-Za-z0-9_\-]{16,})(?![\w.(])")),
    ("google api key", re.compile(r"AIza[0-9A-Za-z_\-]{35}")),
    (
        "app password",
        re.compile(r"(?i:password)\w*['\"]?\s*[:=]\s*['\"]?([a-z]{16}|[a-z]{4}(?: [a-z]{4}){3})(?![a-z])"),
    ),
    ("+91 phone number", re.compile(r"\+91[\s-]?([6-9]\d{4}[\s-]?\d{5})(?!\d)")),
    ("91XXXXXXXXXX phone number", re.compile(r"(?<![\d+])(91[6-9]\d{9})(?!\d)")),
]

# Obvious placeholders used in .env.example, README and tests. Compared against the captured value.
PLACEHOLDERS = {
    "123456",            # CALLMEBOT_APIKEY placeholder
    "abcdabcdabcdabcd",  # IMAP_APP_PASSWORD placeholder
    "919876543210",      # README / .env.example phone
    "98765 43210",
    "9876543210",
    "919999000111",      # test canary phone
}

FORBIDDEN_NAMES = {".env", "config.yaml"}
FORBIDDEN_DIRS = ("state/",)
MUST_IGNORE = (".env", "config.yaml", "state/state.json")
SEP = "\x1e"


@dataclass(frozen=True)
class Finding:
    kind: str
    where: str
    commit: str = ""

    def render(self) -> str:
        return f"FOUND {self.kind}: {self.where}" + (f" @ {self.commit[:10]}" if self.commit else "")


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed")
    return proc.stdout.decode("utf-8", errors="replace")


def _value(match: re.Match[str]) -> str:
    return match.group(1) if match.groups() else match.group(0)


def scan_text(text: str) -> list[str]:
    """Pattern names found in text (placeholders ignored). Never returns values."""
    kinds = []
    for kind, pattern in PATTERNS:
        for m in pattern.finditer(text):
            if _value(m) not in PLACEHOLDERS:
                kinds.append(kind)
                break
    return kinds


def read_imap_user(env_file: Path) -> str | None:
    value = os.environ.get("IMAP_USER", "").strip()
    if not value and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            key, sep, rest = line.strip().partition("=")
            if sep and key.strip() == "IMAP_USER":
                value = rest.strip().strip("\"'")
    return value.lower() or None


def check_tracked(repo: Path) -> list[Finding]:
    findings = []
    for path in git(repo, "ls-files", "-z").split("\0"):
        if not path:
            continue
        name = path.rsplit("/", 1)[-1]
        if name in FORBIDDEN_NAMES or any(path.startswith(d) for d in FORBIDDEN_DIRS):
            findings.append(Finding("tracked file that must stay private", path))
    for path in MUST_IGNORE:
        proc = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--no-index", path], capture_output=True)
        if proc.returncode != 0:
            findings.append(Finding("not covered by .gitignore", path))
    return findings


def check_history(repo: Path, imap_user: str | None) -> tuple[list[Finding], bool]:
    findings: list[Finding] = []
    user_found = False
    seen: set[tuple[str, str, str]] = set()

    def add(kind: str, where: str, commit: str) -> None:
        key = (kind, where, commit)
        if key not in seen:
            seen.add(key)
            findings.append(Finding(kind, where, commit))

    # Commit messages and author/committer emails.
    log = git(repo, "log", "--all", "--format=%H%x1f%ae%x1f%ce%x1f%B%x1e")
    for record in log.split(SEP):
        parts = record.strip("\n").split("\x1f", 3)
        if len(parts) < 4:
            continue
        sha, author, committer, message = parts
        for kind in scan_text(message):
            add(kind, "(commit message)", sha)
        if imap_user and imap_user in message.lower():
            user_found = True
            add("IMAP_USER value", "(commit message)", sha)
        if imap_user and imap_user in {author.lower(), committer.lower()}:
            user_found = True
            add("IMAP_USER value as commit author/committer email", "(commit metadata)", sha)

    # Added lines of every patch.
    patch = git(repo, "log", "-p", "--all", "--no-color", "--no-ext-diff", "--no-textconv", "--format=%x1e%H")
    commit, path = "", "(unknown file)"
    for line in patch.split("\n"):  # not splitlines(): it treats the \x1e separator as a line break
        line = line.rstrip("\r")
        if line.startswith(SEP):
            commit, path = line[1:].strip(), "(unknown file)"
        elif line.startswith("diff --git "):
            path = line.rsplit(" b/", 1)[-1]
        elif line.startswith("+++ "):
            if line != "+++ /dev/null":
                path = line[4:].removeprefix("b/")
        elif line.startswith("+"):
            content = line[1:]
            for kind in scan_text(content):
                add(kind, path, commit)
            if imap_user and imap_user in content.lower():
                user_found = True
                add("IMAP_USER value", path, commit)
    return findings, user_found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan this repo and its history for secrets before pushing.")
    parser.add_argument("--repo", default=".", help="repository root (default: current folder)")
    parser.add_argument("--env-file", default=None, help="where to read IMAP_USER from (default: <repo>/.env)")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    env_file = Path(args.env_file) if args.env_file else repo / ".env"
    try:
        git(repo, "rev-parse", "--git-dir")
        imap_user = read_imap_user(env_file)
        findings = check_tracked(repo)
        history, user_found = check_history(repo, imap_user)
        findings += history
    except (RuntimeError, OSError) as exc:
        print(f"secret scan could not run ({type(exc).__name__}: is git installed and is this a repo?)")
        return 2

    if imap_user is None:
        print("IMAP_USER check: skipped (no IMAP_USER in .env or the environment)")
    else:
        print(f"IMAP_USER check: {'FOUND (see below)' if user_found else 'not found'}")

    if not findings:
        print("secret scan: clean")
        return 0
    for f in findings:
        print(f.render())
    print(f"secret scan: {len(findings)} finding(s). Nothing was printed but locations.")
    return 1


if __name__ == "__main__":
    sys.exit(main())

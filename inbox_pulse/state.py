"""Processed-mail memory. Stores SHA-256 hashes and timestamps only, never content.

Format (state/state.json):
  {"version": 1,
   "seen":    {"<sha256>": "<iso time processed>"},
   "pending": {"<sha256>": {"first": "<iso>", "attempts": n}}}

"pending" = classified important but WhatsApp delivery failed; retried next run.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

RETENTION = timedelta(days=14)
PENDING_MAX_AGE = timedelta(days=1)
PENDING_MAX_ATTEMPTS = 6


def message_key(message_id: str | None, fallback: str = "") -> str:
    """Stable hash for a message. Falls back to a hash of date/from/subject if no Message-ID."""
    mid = (message_id or "").strip().strip("<>").strip().lower()
    material = f"mid:{mid}" if mid else f"nomid:{fallback}"
    return hashlib.sha256(material.encode("utf-8", errors="replace")).hexdigest()


def _parse(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class State:
    seen: dict[str, str] = field(default_factory=dict)
    pending: dict[str, dict] = field(default_factory=dict)

    # --- queries ---
    def is_seen(self, key: str) -> bool:
        return key in self.seen

    def is_pending(self, key: str) -> bool:
        return key in self.pending

    # --- updates ---
    def mark_seen(self, key: str, now: datetime) -> None:
        self.seen[key] = now.astimezone(timezone.utc).isoformat(timespec="seconds")
        self.pending.pop(key, None)

    def mark_pending(self, key: str, now: datetime) -> None:
        entry = self.pending.get(key) or {"first": now.astimezone(timezone.utc).isoformat(timespec="seconds"), "attempts": 0}
        entry["attempts"] = int(entry.get("attempts", 0)) + 1
        self.pending[key] = entry

    def prune(self, now: datetime) -> int:
        """Drop seen hashes older than 14 days; give up on stale pending alerts."""
        removed = 0
        cutoff = now - RETENTION
        for key, ts in list(self.seen.items()):
            dt = _parse(ts)
            if dt is None or dt < cutoff:
                del self.seen[key]
                removed += 1
        for key, entry in list(self.pending.items()):
            first = _parse(str(entry.get("first", "")))
            if first is None or now - first > PENDING_MAX_AGE or int(entry.get("attempts", 0)) >= PENDING_MAX_ATTEMPTS:
                del self.pending[key]
                self.mark_seen(key, now)  # stop retrying, never re-alert
        return removed

    # --- persistence ---
    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "State":
        p = Path(path)
        if not p.is_file():
            return cls()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()  # corrupt state: start fresh rather than crash
        if not isinstance(data, dict):
            return cls()
        seen = data.get("seen") if isinstance(data.get("seen"), dict) else {}
        pending = data.get("pending") if isinstance(data.get("pending"), dict) else {}
        return cls(
            seen={str(k): str(v) for k, v in seen.items()},
            pending={str(k): v for k, v in pending.items() if isinstance(v, dict)},
        )

    def save(self, path: str | os.PathLike[str]) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"version": 1, "seen": self.seen, "pending": self.pending}, indent=0, sort_keys=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

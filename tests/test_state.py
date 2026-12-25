import json
from datetime import datetime, timedelta, timezone

from inbox_pulse.state import PENDING_MAX_ATTEMPTS, State, message_key

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def test_message_key_normalises_and_hashes():
    a = message_key("<ABC@mail.example.com>")
    b = message_key(" abc@mail.example.com ")
    assert a == b and len(a) == 64
    assert "abc" not in a
    assert message_key(None, "x") != message_key(None, "y")


def test_roundtrip_stores_hashes_only(tmp_path):
    p = tmp_path / "state" / "state.json"
    s = State()
    s.mark_seen(message_key("<secret-id@example.com>"), NOW)
    s.save(p)
    raw = p.read_text(encoding="utf-8")
    assert "secret-id" not in raw and "example.com" not in raw
    loaded = State.load(p)
    assert loaded.is_seen(message_key("<secret-id@example.com>"))


def test_prune_after_14_days():
    s = State()
    s.mark_seen("old", NOW - timedelta(days=15))
    s.mark_seen("new", NOW - timedelta(days=13))
    assert s.prune(NOW) == 1
    assert not s.is_seen("old") and s.is_seen("new")


def test_pending_then_seen():
    s = State()
    s.mark_pending("k", NOW)
    assert s.is_pending("k") and not s.is_seen("k")
    s.mark_seen("k", NOW)
    assert not s.is_pending("k") and s.is_seen("k")


def test_pending_gives_up():
    s = State()
    for _ in range(PENDING_MAX_ATTEMPTS):
        s.mark_pending("k", NOW)
    s.prune(NOW)
    assert not s.is_pending("k") and s.is_seen("k")
    s2 = State()
    s2.mark_pending("k", NOW - timedelta(days=2))
    s2.prune(NOW)
    assert s2.is_seen("k")


def test_corrupt_state_starts_fresh(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{not json", encoding="utf-8")
    assert State.load(p).seen == {}
    p.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert State.load(p).seen == {}

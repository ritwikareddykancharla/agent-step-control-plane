from __future__ import annotations

import sqlite3

import pytest

from agent_step_control.replay import effective_events, fold
from agent_step_control.store import EventStore


@pytest.fixture
def store(tmp_path):
    s = EventStore(tmp_path / "s.db")
    s.create_session("a", "task", "converse-tools")
    for i in range(6):
        s.append("a", "note", {"i": i})
    return s


def raw(store):
    return sqlite3.connect(store.db_path)


def test_chain_verifies(store):
    events, issue = store.load_verified("a")
    assert issue is None and [e.seq for e in events] == [1, 2, 3, 4, 5, 6]
    assert events[1].prev_hash == events[0].hash


def test_detects_changed_payload(store):
    with raw(store) as c:
        c.execute("UPDATE events SET payload = ? WHERE session_id = 'a' AND seq = 3", ('{"i":99}',))
    events, issue = store.load_verified("a")
    assert issue.seq == 3 and len(events) == 2


def test_detects_deleted_row(store):
    with raw(store) as c:
        c.execute("DELETE FROM events WHERE session_id = 'a' AND seq = 4")
    events, issue = store.load_verified("a")
    assert issue.seq == 4 and "missing" in issue.reason and len(events) == 3


def test_detects_truncated_tail(store):
    with raw(store) as c:
        c.execute("DELETE FROM events WHERE session_id = 'a' AND seq = 6")
    events, issue = store.load_verified("a")
    assert issue.seq == 6 and len(events) == 5


def test_truncate_moves_rows_to_quarantine_and_chain_continues(store):
    with raw(store) as c:
        c.execute("UPDATE events SET type = 'x' WHERE session_id = 'a' AND seq = 3")
    assert store.truncate_from("a", 3) == 4
    store.append("a", "note", {"after": True})
    events, issue = store.load_verified("a")
    assert issue is None and [e.seq for e in events] == [1, 2, 3]
    with raw(store) as c:
        assert c.execute("SELECT COUNT(*) FROM events_quarantine").fetchone()[0] == 4


def test_concurrent_appends_keep_one_chain(store):
    import threading

    def work():
        for i in range(50):
            store.append("a", "note", {"t": i})

    threads = [threading.Thread(target=work) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    events, issue = store.load_verified("a")
    assert issue is None and len(events) == 306


def test_fold_rebuilds_files_from_deltas_and_rewind_drops_later_events(mgr, by_kind):
    t = by_kind("wrong_file")
    sid = mgr.create(t, "converse-tools")
    mgr.resume(sid, inline=True)
    st = mgr.state(sid)
    assert st.status == "completed" and st.files != t["repo"]
    events, _ = mgr.rt.store.load_verified(sid)
    # State at any earlier point is the fold of a prefix.
    k = t["planted"]["index"]
    before = fold(sid, [e for e in events if e.seq < st.steps[k].seq])
    assert before.files == t["repo"]  # nothing before the planted edit changes a file in this task shape
    mgr.decide(sid, k, "reject", note="wrong file")
    events, _ = mgr.rt.store.load_verified(sid)
    eff = effective_events(events)
    assert len(eff) < len(events) and eff[-1].type == "decision" and eff[-2].type == "rewind"
    st2 = fold(sid, events)
    assert st2.status == "paused" and len(st2.steps) == k + 1 and st2.files == t["repo"]
    assert st2.steps[k].prior and st2.steps[k].prior[0]["result"]["exit_code"] == 0


def test_verified_read_is_consistent_while_another_thread_appends(store):
    import threading

    stop = threading.Event()

    def writer():
        for _ in range(1500):
            if stop.is_set():
                break
            store.append("a", "note", {"x": 1})

    t = threading.Thread(target=writer)
    t.start()
    try:
        for _ in range(300):
            _, issue = store.load_verified("a")
            assert issue is None
    finally:
        stop.set()
        t.join()

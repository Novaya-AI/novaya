"""The index maintains ITSELF.

Codewiki already knew when it had gone stale — it printed a banner telling a
human to run `novgraph index`. But the consumer is an agent working
continuously, and every file it writes widens the drift, so that advice was
addressed to nobody. These tests pin the loop actually closing: drift is
noticed, the rebuild happens on its own, and the next answer is current.

The load-bearing guarantees are the ones that keep it from becoming a problem
of its own: it never blocks the query, never fires in a loop, and a failed
refresh degrades to a stale answer rather than a failed query.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from core import novgraph as cw


def _settle(key: str, timeout: float = 60.0) -> bool:
    """Wait for the background refresh to finish. Returns False on timeout."""
    end = time.time() + timeout
    while time.time() < end:
        if not cw.refresh_in_flight(key):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(autouse=True)
def _clean_refresh_state():
    """Debounce state is module-global; a leaked entry would silently disable
    the refresh in the next test."""
    with cw._refresh_lock:
        cw._refresh_inflight.clear()
        cw._refresh_last.clear()
    yield
    _settle("", timeout=0)
    with cw._refresh_lock:
        cw._refresh_inflight.clear()
        cw._refresh_last.clear()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "cw.db", raising=False)
    monkeypatch.setenv("CODEWIKI_AUTO_REFRESH", "1")
    # The fixture indexes below, so the production 5-minute debounce would
    # (correctly) suppress every refresh in these tests. Tests that exercise the
    # debounce itself set their own interval.
    monkeypatch.setattr(cw, "_REFRESH_MIN_INTERVAL", 0.0, raising=False)
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("def one(): pass\n", encoding="utf-8")

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    git("init")
    git("config", "user.email", "t@t"); git("config", "user.name", "T")
    git("add", "-A"); git("commit", "-m", "first")
    cw.index_codebase(root, display="proj")
    return root, str(root.resolve()).replace("\\", "/")


def test_a_stale_index_repairs_itself(repo):
    """The whole point: nobody runs a command, and the graph catches up."""
    root, key = repo
    (root / "pkg" / "brand_new.py").write_text("def two(): pass\n", encoding="utf-8")
    assert cw.index_staleness(key, root=root)["stale"] is True

    assert cw.request_refresh(key, root=root) is True
    assert _settle(key), "background refresh never finished"

    st = cw.index_staleness(key, root=root)
    assert st["stale"] is False, "index did not catch up on its own"
    assert st["unindexed"] == 0
    # and the file it had never seen is now answerable
    assert any("brand_new.py" in (r.get("path") or "")
               for r in cw.search_structure("two", codebase=key))


def test_the_refresh_does_not_block_the_caller(repo):
    """An agent's query must never wait on a reindex."""
    root, key = repo
    (root / "pkg" / "b.py").write_text("def three(): pass\n", encoding="utf-8")
    t0 = time.time()
    cw.request_refresh(key, root=root)
    assert (time.time() - t0) < 1.0, "request_refresh blocked on the rebuild"
    _settle(key)


def test_it_is_debounced_so_an_editing_agent_cannot_loop_it(repo):
    """Every keystroke makes the index stale; without a debounce this would
    reindex forever."""
    root, key = repo
    (root / "pkg" / "c.py").write_text("def four(): pass\n", encoding="utf-8")
    assert cw.request_refresh(key, root=root, min_interval=0) is True
    assert _settle(key)
    # The agent keeps typing, so the index is stale again immediately — but a
    # rebuild just happened, so another one must NOT start.
    (root / "pkg" / "d.py").write_text("def five(): pass\n", encoding="utf-8")
    assert cw.index_staleness(key, root=root)["stale"] is True
    assert cw.request_refresh(key, root=root, min_interval=300) is False


def test_a_refresh_by_another_process_counts_for_this_one(repo):
    """Claude Code, Codex, the API server and the CLI are separate processes on
    one DB. Without a SHARED clock they would each rebuild simultaneously and
    fight for the write lock, so a recent rebuild by anyone must suppress ours —
    even though this process has no in-memory record of it."""
    root, key = repo
    (root / "pkg" / "j.py").write_text("def eleven(): pass\n", encoding="utf-8")
    # Simulate "another process just reindexed": the in-process debounce is
    # empty, only the persisted clock knows.
    cw.index_codebase(root)
    with cw._refresh_lock:
        cw._refresh_inflight.clear()
        cw._refresh_last.clear()

    assert cw._indexed_within(key, 300) is True
    assert cw.request_refresh(key, root=root, min_interval=300) is False


def test_a_second_request_while_one_runs_does_not_start_another(repo):
    root, key = repo
    (root / "pkg" / "e.py").write_text("def six(): pass\n", encoding="utf-8")
    first = cw.request_refresh(key, root=root)
    second = cw.request_refresh(key, root=root)   # in flight → True, not a new thread
    assert first is True and second is True
    _settle(key)


def test_it_can_be_turned_off(repo, monkeypatch):
    root, key = repo
    monkeypatch.setenv("CODEWIKI_AUTO_REFRESH", "0")
    (root / "pkg" / "f.py").write_text("def seven(): pass\n", encoding="utf-8")
    assert cw.request_refresh(key, root=root) is False
    assert cw.index_staleness(key, root=root)["stale"] is True   # left alone


def test_a_broken_refresh_degrades_to_stale_not_to_an_exception(repo, monkeypatch):
    """A failed rebuild must never surface as a failed query."""
    root, key = repo
    # Patching the indexer only reaches a rebuild running in THIS process, so
    # pin it here; the detached-subprocess path is covered by its own tests.
    monkeypatch.setenv("CODEWIKI_REFRESH_INPROCESS", "1")

    def boom(*a, **k):
        raise RuntimeError("indexer exploded")
    monkeypatch.setattr(cw, "index_codebase", boom)

    (root / "pkg" / "g.py").write_text("def eight(): pass\n", encoding="utf-8")
    assert cw.request_refresh(key, root=root) is True     # does not raise
    assert _settle(key)
    assert cw.index_staleness(key, root=root)["stale"] is True


def test_the_banner_stops_telling_the_agent_to_run_a_command_it_does_not_need(repo):
    root, key = repo
    (root / "pkg" / "h.py").write_text("def nine(): pass\n", encoding="utf-8")
    st = cw.index_staleness(key, root=root)

    manual = cw.describe_staleness(st)
    assert "run `novgraph index`" in manual

    auto = cw.describe_staleness(st, refreshing=True)
    assert "run `novgraph index`" not in auto
    assert "refreshing now" in auto
    # the drift itself is still reported either way — the answer IS still stale
    assert "NOT in the graph" in auto


def test_the_query_path_triggers_the_repair(repo):
    """Wired where it matters: an ordinary bridge query notices and acts."""
    from core import novgraph_bridge as bridge
    root, key = repo
    (root / "pkg" / "i.py").write_text("def ten(): pass\n", encoding="utf-8")

    note = bridge._stale_note(key)
    assert "INDEX IS STALE" in note
    assert "refreshing now" in note, "the query path noticed drift but did not repair it"
    assert _settle(key)
    assert cw.index_staleness(key, root=root)["stale"] is False


# ── the refresh must outlive the process that asked for it ──────────────────
# The consumer is `codewiki <cmd>`: a process that prints an answer and exits in
# well under a second, while a rebuild takes seconds to minutes. Every test
# above this line runs inside one long-lived interpreter that politely waits, so
# all of them passed while the real CLI never once finished a refresh.

_ASK_AND_EXIT = (
    "import sys;"
    "sys.path.insert(0, sys.argv[1]);"
    "from pathlib import Path;"
    "from core import novgraph as cw;"
    "cw._DB_PATH = Path(sys.argv[2]);"
    "cw._REFRESH_MIN_INTERVAL = 0.0;"
    "print(cw.request_refresh(sys.argv[3], root=sys.argv[4]));"
)


def _ask_from_a_dying_process(repo_root, db_path, key, root) -> str:
    """Exactly what the CLI does: request the refresh, print, exit immediately."""
    r = subprocess.run([__import__("sys").executable, "-c", _ASK_AND_EXIT,
                        str(repo_root), str(db_path), key, str(root)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_the_rebuild_survives_the_process_that_asked_for_it(repo, tmp_path):
    """THE regression: a one-shot CLI call must leave a rebuild that completes.

    The refresh used to run on a daemon thread, which the interpreter kills on
    exit without running its cleanup — so the reindex died mid-flight, the
    clock never advanced, and the banner's promise that 'the next query will be
    current' was never once kept for the tool's primary consumer.
    """
    root, key = repo
    (root / "pkg" / "survivor.py").write_text("def survives(): pass\n", encoding="utf-8")
    assert cw.index_staleness(key, root=root)["stale"] is True

    repo_root = Path(cw.__file__).resolve().parent.parent
    assert _ask_from_a_dying_process(repo_root, cw._DB_PATH, key, root) == "True"

    # The asking process is GONE. The rebuild has to finish anyway — and this
    # process has to NOTICE, without anyone clearing its memo by hand: the
    # rebuild happened somewhere it could never reach.
    end = time.time() + 120
    while time.time() < end and cw.index_staleness(key, root=root)["stale"]:
        time.sleep(0.25)

    assert cw.index_staleness(key, root=root)["stale"] is False, (
        "the refresh died with the process that requested it")
    assert any("survivor.py" in (r.get("path") or "")
               for r in cw.search_structure("survives", codebase=key))


def test_a_second_short_lived_caller_does_not_start_a_rival_rebuild(repo):
    """Separate processes share no memory, so the claim they coordinate on has
    to be the stored one — otherwise every CLI call during a long rebuild starts
    another, and they fight over the same database."""
    root, key = repo
    (root / "pkg" / "rival.py").write_text("def rival(): pass\n", encoding="utf-8")

    assert cw._claim_refresh(key) is True        # a rebuild is running somewhere
    assert cw.refresh_in_flight(key) is True     # ...and everyone can see it
    with cw._refresh_lock:                       # a caller with no memory of it
        cw._refresh_inflight.clear()
        cw._refresh_last.clear()

    # It reports the refresh as under way without launching a second one.
    assert cw.request_refresh(key, root=root, min_interval=0) is True
    con = cw._db()
    try:
        started = con.execute("SELECT refreshing_at FROM codebases WHERE codebase=?",
                              (key,)).fetchone()[0]
    finally:
        con.close()
    cw._release_refresh(key)
    assert cw.refresh_in_flight(key) is False
    assert started > 0


def test_an_abandoned_claim_does_not_freeze_the_index_forever(repo):
    """A process killed mid-rebuild leaves its claim behind. If that were
    permanent the index could never self-heal again."""
    root, key = repo
    con = cw._db()
    try:                                          # a claim from long ago
        con.execute("UPDATE codebases SET refreshing_at=? WHERE codebase=?",
                    (time.time() - (cw._REFRESH_LOCK_TTL + 60), key))
        con.commit()
    finally:
        con.close()

    assert cw.refresh_in_flight(key) is False, "a dead claim still reads as running"
    assert cw._claim_refresh(key) is True, "a dead claim was never reclaimed"
    cw._release_refresh(key)

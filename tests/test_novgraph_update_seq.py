"""
Update numbers (`seq`) — Nexus's own serial for every ingested git commit.

Git has no such thing by design (SHAs are opaque and unordered), so this is the
system's own timeline: stable, per-codebase, human-referenceable ("#42"). These
lock the properties that make a serial trustworthy: it counts up, it is never
reassigned, recording reasoning for a commit keeps its number, and "#42" resolves
to exactly that one change.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import core.novgraph as cw


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                   text=True, timeout=20)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "cw.db", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _git(root, "init")
    _git(root, "config", "user.email", "t@t.local")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "first commit")
    (root / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "second commit")
    (root / "c.py").write_text("def c():\n    return 3\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "third commit")
    cw.index_codebase(root, display="proj")
    cw.backfill_whys(root)
    return root


def _feed(root):
    return cw.get_why_feed(codebase=cw._codebase_key(root), limit=50)


# ── the numbers themselves ──────────────────────────────────────────────────

def test_every_commit_gets_a_number(repo):
    feed = _feed(repo)
    assert len(feed) == 3
    assert sorted(w["seq"] for w in feed) == [1, 2, 3]


def test_numbers_follow_history_order(repo):
    by_subject = {w["subject"]: w["seq"] for w in _feed(repo)}
    assert by_subject["first commit"] < by_subject["second commit"] < by_subject["third commit"]


def test_new_commit_gets_the_next_number(repo):
    (repo / "d.py").write_text("def d():\n    return 4\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "fourth commit")
    cw.backfill_whys(repo)
    feed = _feed(repo)
    assert len(feed) == 4
    assert next(w["seq"] for w in feed if w["subject"] == "fourth commit") == 4


def test_resync_does_not_renumber(repo):
    before = {w["commit"]: w["seq"] for w in _feed(repo)}
    cw.backfill_whys(repo)      # sync re-runs backfill on every HEAD move
    cw.backfill_whys(repo)
    assert {w["commit"]: w["seq"] for w in _feed(repo)} == before


def test_numbers_are_unique_per_codebase(repo):
    seqs = [w["seq"] for w in _feed(repo)]
    assert len(seqs) == len(set(seqs))


# ── stability across the record-why upgrade ─────────────────────────────────

def test_recording_why_keeps_the_number(repo):
    target = next(w for w in _feed(repo) if w["subject"] == "second commit")
    full = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD~1"],
                          capture_output=True, text=True).stdout.strip()
    cw.record_why(full, intent="fix", reasoning="chose X over Y",
                  why="close the race", subject="second commit", root=repo)
    after = next(w for w in _feed(repo) if w["seq"] == target["seq"])
    assert after["source"] == "nexus"          # upgraded in place
    assert after["why"] == "close the race"
    assert len(_feed(repo)) == 3               # not duplicated
    seqs = [w["seq"] for w in _feed(repo)]
    assert sorted(seqs) == [1, 2, 3]           # nothing renumbered


# ── referencing a change by its number ──────────────────────────────────────

def test_hash_ref_parsing():
    assert cw.parse_update_ref("#42") == 42
    assert cw.parse_update_ref("update 42") == 42
    assert cw.parse_update_ref("42") == 42
    assert cw.parse_update_ref("core/router.py") is None
    assert cw.parse_update_ref("057ce07243") is None   # a SHA is not a number
    assert cw.parse_update_ref("") is None


def test_lookup_by_number_returns_exactly_that_change(repo):
    key = cw._codebase_key(repo)
    hits = cw.search_why("#2", codebase=key)
    assert len(hits) == 1
    assert hits[0]["seq"] == 2
    assert hits[0]["subject"] == "second commit"


def test_unknown_number_falls_through_to_search(repo):
    # #99 doesn't exist — must not crash, and must not invent a match.
    assert all(w["seq"] != 99 for w in cw.search_why("#99", codebase=cw._codebase_key(repo)))


def test_number_shown_in_agent_facing_text(repo):
    out = cw._fmt_why(cw.search_why("#1", codebase=cw._codebase_key(repo)))
    assert "#1" in out


# ── full accountability: get_update() ───────────────────────────────────────

def test_update_detail_has_the_whole_story(repo):
    key = cw._codebase_key(repo)
    u = cw.get_update("#2", codebase=key)
    assert u["found"] and u["seq"] == 2
    assert u["subject"] == "second commit"
    assert u["sha"] and len(u["sha"]) == 40          # full sha for git ops
    # git's own account of the change
    assert any(s["path"] == "b.py" for s in u["stats"])
    assert u["insertions"] >= 1
    assert "def b" in u["diff"]                       # the real patch
    # timeline context
    assert u["prev_seq"] == 1 and u["next_seq"] == 3


def test_update_lookup_by_sha_and_by_number_agree(repo):
    key = cw._codebase_key(repo)
    by_num = cw.get_update("#3", codebase=key)
    by_sha = cw.get_update(by_num["commit"], codebase=key)
    assert by_sha["found"] and by_sha["sha"] == by_num["sha"]


def test_update_detail_carries_captured_reasoning(repo):
    key = cw._codebase_key(repo)
    sha = cw.get_update("#1", codebase=key)["sha"]
    cw.record_why(sha, intent="ship the base", reasoning="kept it minimal",
                  why="initial import", subject="first commit", root=repo)
    u = cw.get_update("#1", codebase=key)
    assert u["source"] == "nexus"
    assert u["intent"] == "ship the base" and u["reasoning"] == "kept it minimal"
    assert u["seq"] == 1                              # number survived the upgrade


def test_update_relates_changes_touching_the_same_file(repo):
    # Touch a.py again → the new update should relate back to the first one.
    (repo / "a.py").write_text("def a():\n    return 99\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "change a again")
    cw.backfill_whys(repo)
    key = cw._codebase_key(repo)
    u = cw.get_update("#4", codebase=key)
    assert any(r["file"] == "a.py" and r["seq"] == 1 for r in u["related"])


def test_unknown_update_is_reported_not_faked(repo):
    u = cw.get_update("#999", codebase=cw._codebase_key(repo))
    assert u["found"] is False


def test_ref_head_resolves_to_the_actual_current_commit(repo):
    """'HEAD' is record_why's own documented default for `commit` — get_update
    must honour the same meaning for `ref`, not fall into subject-fragment
    search (where a commit whose subject happens to CONTAIN the word "HEAD"
    would win by accident instead)."""
    key = cw._codebase_key(repo)
    by_head = cw.get_update("HEAD", codebase=key)
    by_num = cw.get_update("#3", codebase=key)
    assert by_head["found"]
    assert by_head["sha"] == by_num["sha"]
    assert by_head["subject"] == "third commit"


def test_ref_head_tilde_resolves_via_git(repo):
    key = cw._codebase_key(repo)
    by_ref = cw.get_update("HEAD~1", codebase=key)
    by_num = cw.get_update("#2", codebase=key)
    assert by_ref["found"] and by_ref["sha"] == by_num["sha"]


def test_huge_diff_is_capped(repo):
    (repo / "big.py").write_text("\n".join(f"x{i} = {i}" for i in range(5000)),
                                 encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "big file")
    cw.backfill_whys(repo)
    key = cw._codebase_key(repo)
    u = cw.get_update("#4", codebase=key, max_diff_bytes=2000)
    assert u["diff_truncated"] is True and len(u["diff"]) <= 2000


# ── history INSIDE the knowledge graph (what agents query) ──────────────────

def test_updates_become_graph_nodes_linked_to_their_files(repo):
    key = cw._codebase_key(repo)
    g = cw.get_graph(codebase=key, focus="#2", depth=1)
    assert g["resolved"] == "update:2"
    assert any(e["type"] == "changed" and e["dst"] == "b.py" for e in g["edges"])
    node = next(n for n in g["nodes"] if n["id"] == "update:2")
    assert node["kind"] == "update" and node["name"] == "#2"


def test_file_neighbourhood_includes_its_history(repo):
    key = cw._codebase_key(repo)
    g = cw.get_graph(codebase=key, focus="b.py", depth=1)
    assert any(e["type"] == "changed" and e["src"] == "update:2" for e in g["edges"])


def test_connections_show_which_updates_changed_a_file(repo):
    key = cw._codebase_key(repo)
    out = cw._fmt_connections(cw.get_connections("b.py", codebase=key))
    assert "#2" in out and "changed" in out.lower()


def test_architecture_overview_is_not_polluted_by_history(repo):
    """Every update touches files, so history nodes would bury the structure —
    the file-level overview must stay architectural."""
    key = cw._codebase_key(repo)
    g = cw.get_graph(codebase=key)          # no focus = architecture
    assert not any(n["id"].startswith("update:") for n in g["nodes"])
    assert not any(e["type"] == "changed" for e in g["edges"])


def test_history_nodes_stay_out_of_symbol_search_and_consensus(repo):
    key = cw._codebase_key(repo)
    # not in the nodes table → not in structure search
    assert all(not h.get("path", "").startswith("update:")
               for h in cw.search_structure("second", codebase=key, limit=20))
    # 'changed' is not a dependency type → architecture maths unaffected
    con = cw._db()
    n_updates = con.execute("SELECT COUNT(*) FROM nodes WHERE codebase=? AND kind='update'",
                            (key,)).fetchone()[0]
    con.close()
    assert n_updates == 0


def test_change_edges_carry_the_recorded_why(repo):
    key = cw._codebase_key(repo)
    sha = cw.get_update("#3", codebase=key)["sha"]
    cw.record_why(sha, why="tightened the c path", subject="third commit", root=repo)
    cw.backfill_whys(repo)                  # rebuilds history edges
    g = cw.get_graph(codebase=key, focus="#3", depth=1)
    e = next(e for e in g["edges"] if e["type"] == "changed")
    assert "tightened the c path" in e["description"]


def test_recording_a_why_never_forgets_what_the_commit_touched(repo):
    """Regression: record_why does INSERT OR REPLACE, so a caller that omits
    `files` used to blank the list the git backfill had populated — silently
    dropping the update's history edges and its co-change contribution."""
    key = cw._codebase_key(repo)
    before = cw.get_update("#2", codebase=key)["files"]
    assert "b.py" in before
    sha = cw.get_update("#2", codebase=key)["sha"]
    cw.record_why(sha, why="no files passed", subject="second commit", root=repo)
    assert cw.get_update("#2", codebase=key)["files"] == before


def test_change_edges_rebuild_and_do_not_duplicate(repo):
    key = cw._codebase_key(repo)
    con = cw._db()
    before = con.execute("SELECT COUNT(*) FROM edges WHERE codebase=? AND type='changed'",
                         (key,)).fetchone()[0]
    con.close()
    cw.backfill_whys(repo)
    cw.backfill_whys(repo)
    con = cw._db()
    after = con.execute("SELECT COUNT(*) FROM edges WHERE codebase=? AND type='changed'",
                        (key,)).fetchone()[0]
    con.close()
    assert before == after and before > 0


def test_agent_facing_update_text_is_complete(repo):
    key = cw._codebase_key(repo)
    txt = cw._fmt_update(cw.get_update("#2", codebase=key))
    assert "Update #2" in txt
    assert "b.py" in txt                    # what changed
    assert "def b" in txt                   # the actual diff
    assert "Timeline:" in txt               # navigation to neighbours


def test_unknown_update_text_is_honest(repo):
    txt = cw._fmt_update(cw.get_update("#999", codebase=cw._codebase_key(repo)))
    assert "No update matching" in txt


# ── migration of history that predates the column ───────────────────────────

def test_existing_history_is_numbered_chronologically(repo, monkeypatch):
    """An older DB has rows with no seq; opening it must number them oldest-first
    so #1 is genuinely the first change, not whatever row sqlite returned first."""
    key = cw._codebase_key(repo)
    con = cw._db()
    # Simulate the pre-seq schema: no unique index, every row unnumbered.
    con.execute("DROP INDEX IF EXISTS idx_whys_seq")
    con.execute("UPDATE whys SET seq=0 WHERE codebase=?", (key,))
    con.commit()
    con.close()
    cw._db().close()            # reopening runs the migration
    feed = _feed(repo)
    assert sorted(w["seq"] for w in feed) == [1, 2, 3]
    by_subject = {w["subject"]: w["seq"] for w in feed}
    assert by_subject["first commit"] == 1
    assert by_subject["third commit"] == 3

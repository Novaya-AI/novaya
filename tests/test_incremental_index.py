"""Incremental indexing — keeping a graph current must not cost what building it did.

Re-indexing re-parsed every file every time, so a refresh was as expensive as a
first index. That is why refreshes were rare, why the index was usually stale,
and why _MAX_FILES has to exist at all. Parsing is the whole expense; everything
after it is dictionary work over data already in memory.

The cache is keyed on file CONTENT, which is what makes reuse exact rather than
approximate: the same bytes cannot parse to a different answer.
"""
from __future__ import annotations

import subprocess

import pytest

import core.novgraph as cw


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "cw.db", raising=False)
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "auth.py").write_text(
        'class Session:\n    """Holds a signed-in user\'s identity."""\n\n'
        'def login(u):\n    """Authenticate a user and return a session token."""\n'
        "    return check(u)\n\n"
        'def check(u):\n    """Verify a credential against the store."""\n'
        "    return True\n", encoding="utf-8")
    (root / "pkg" / "api.py").write_text(
        "from pkg.auth import login\n\n"
        'def handler(r):\n    """Handle an inbound request by authenticating it."""\n'
        "    return login(r)\n", encoding="utf-8")

    def git(*a):
        subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)

    git("init"); git("config", "user.email", "t@t"); git("config", "user.name", "T")
    git("add", "-A"); git("commit", "-m", "initial")
    return root, str(root.resolve()).replace("\\", "/")


def test_the_first_index_parses_everything(repo):
    root, _key = repo
    rep = cw.index_codebase(root, display="proj")
    assert rep["parsed"] == rep["files"] > 0
    assert rep["reused"] == 0


def test_an_unchanged_repo_reparses_nothing(repo):
    root, _key = repo
    first = cw.index_codebase(root, display="proj")
    again = cw.index_codebase(root)
    assert again["parsed"] == 0, "a refresh re-parsed files that had not changed"
    assert again["reused"] == first["files"]


def test_the_graph_is_identical_warm_or_cold(repo):
    """Reuse has to be EXACT. A cache that is merely close would degrade the
    graph a little on every refresh, invisibly, forever."""
    root, key = repo

    def snapshot():
        con = cw._db()
        try:
            nodes = con.execute(
                "SELECT kind,path,name,signature,summary,lineno FROM nodes "
                "WHERE codebase=? ORDER BY kind,path,name", (key,)).fetchall()
            edges = con.execute(
                "SELECT src,dst,type,weight FROM edges WHERE codebase=? AND source='static' "
                "ORDER BY src,dst,type", (key,)).fetchall()
        finally:
            con.close()
        return nodes, edges

    cw.index_codebase(root, display="proj")
    cold = snapshot()
    cw.index_codebase(root)
    warm = snapshot()
    assert warm == cold, "the warm run produced a different graph"


def test_only_the_edited_file_is_reparsed(repo):
    root, _key = repo
    cw.index_codebase(root, display="proj")
    (root / "pkg" / "api.py").write_text(
        "from pkg.auth import login\n\n"
        'def handler(r):\n    """Handle an inbound request by authenticating it."""\n'
        "    return login(r)\n\n"
        'def health():\n    """Report whether the service is up."""\n'
        "    return True\n", encoding="utf-8")
    rep = cw.index_codebase(root)
    assert rep["parsed"] == 1, f"expected one file re-parsed, got {rep['parsed']}"
    assert rep["reused"] == rep["files"] - 1

    con = cw._db()
    try:
        names = {r[0] for r in con.execute(
            "SELECT name FROM nodes WHERE codebase=? AND path='pkg/api.py'",
            (str(root.resolve()).replace("\\", "/"),))}
    finally:
        con.close()
    assert "health" in names, "the edited file's new symbol never reached the graph"


def test_reuse_is_keyed_on_content_not_mtime(repo):
    """A fresh clone, a branch checkout and a restored backup all rewrite mtimes
    on files whose content never changed — exactly when a cache is most valuable
    and an mtime check helps least."""
    root, _key = repo
    cw.index_codebase(root, display="proj")
    target = root / "pkg" / "auth.py"
    body = target.read_text(encoding="utf-8")
    target.write_text(body, encoding="utf-8")          # new mtime, same bytes
    rep = cw.index_codebase(root)
    assert rep["parsed"] == 0, "an untouched file was re-parsed because its mtime moved"


def test_a_deleted_file_leaves_no_nodes_and_no_cache_row(repo):
    root, key = repo
    cw.index_codebase(root, display="proj")
    (root / "pkg" / "api.py").unlink()
    rep = cw.index_codebase(root)

    con = cw._db()
    try:
        nodes = con.execute("SELECT COUNT(*) FROM nodes WHERE codebase=? AND path=?",
                            (key, "pkg/api.py")).fetchone()[0]
        cache = con.execute("SELECT COUNT(*) FROM file_extract WHERE codebase=? AND path=?",
                            (key, "pkg/api.py")).fetchone()[0]
    finally:
        con.close()
    assert nodes == 0, "a deleted file still has nodes in the graph"
    assert cache == 0, "the parse cache kept a row for a file that no longer exists"
    assert rep["files"] == 1


def test_reused_files_node_rows_are_never_touched(repo):
    """A reused file's rows are not merely re-written to the same values — they
    are never touched at all. SQLite assigns a fresh rowid on delete+reinsert,
    so an unchanged rowid across a no-op reindex proves no write happened."""
    root, key = repo
    cw.index_codebase(root, display="proj")

    def rowid_of(path, name):
        con = cw._db()
        try:
            row = con.execute(
                "SELECT rowid FROM nodes WHERE codebase=? AND path=? AND name=?",
                (key, path, name)).fetchone()
        finally:
            con.close()
        return row[0] if row else None

    before = rowid_of("pkg/auth.py", "login")
    cw.index_codebase(root)
    after = rowid_of("pkg/auth.py", "login")
    assert before is not None and before == after


def test_diff_names_exactly_the_changed_file(repo):
    root, key = repo
    cw.index_codebase(root, display="proj")
    (root / "pkg" / "api.py").write_text(
        "from pkg.auth import login\n\n"
        'def handler(r):\n    """Handle an inbound request by authenticating it."""\n'
        "    return login(r)\n\n"
        'def health():\n    """Report whether the service is up."""\n'
        "    return True\n", encoding="utf-8")
    rep = cw.index_codebase(root)
    diff = rep["diff"]
    assert diff["changed_files"] == ["pkg/api.py"]
    assert "pkg/api.py#health" in diff["added_symbols"]
    assert diff["added_files"] == [] and diff["removed_files"] == []
    assert diff["removed_symbols"] == []


def test_diff_reports_a_deleted_file(repo):
    root, key = repo
    cw.index_codebase(root, display="proj")
    (root / "pkg" / "api.py").unlink()
    rep = cw.index_codebase(root)
    diff = rep["diff"]
    assert diff["removed_files"] == ["pkg/api.py"]
    assert "pkg/api.py#handler" in diff["removed_symbols"]


def test_node_vec_pruned_for_removed_symbol_but_not_unchanged_one(repo):
    """A renamed/removed symbol's embedding must not linger forever — but a
    sibling symbol that didn't change must not be needlessly discarded just
    because something else in the same file changed (that would force a
    needless re-embed, and embedding is a model call, not free)."""
    root, key = repo
    cw.index_codebase(root, display="proj")

    con = cw._db()
    try:
        con.execute(
            "INSERT INTO node_vec(codebase,path,name,dim,vec) VALUES(?,?,?,?,?)",
            (key, "pkg/api.py", "handler", 2, "[0.1,0.2]"))
        con.execute(
            "INSERT INTO node_vec(codebase,path,name,dim,vec) VALUES(?,?,?,?,?)",
            (key, "pkg/auth.py", "login", 2, "[0.3,0.4]"))
        con.commit()
    finally:
        con.close()

    # Rename 'handler' away in api.py; auth.py is untouched.
    (root / "pkg" / "api.py").write_text(
        "from pkg.auth import login\n\n"
        'def handle(r):\n    """Handle an inbound request by authenticating it."""\n'
        "    return login(r)\n", encoding="utf-8")
    cw.index_codebase(root)

    con = cw._db()
    try:
        rows = {(p, n) for p, n in con.execute(
            "SELECT path,name FROM node_vec WHERE codebase=?", (key,))}
    finally:
        con.close()
    assert ("pkg/api.py", "handler") not in rows, "a removed symbol's embedding was not pruned"
    assert ("pkg/auth.py", "login") in rows, "an unchanged symbol's embedding was needlessly discarded"


def test_node_vec_pruned_for_a_deleted_file(repo):
    root, key = repo
    cw.index_codebase(root, display="proj")

    con = cw._db()
    try:
        con.execute(
            "INSERT INTO node_vec(codebase,path,name,dim,vec) VALUES(?,?,?,?,?)",
            (key, "pkg/api.py", "handler", 2, "[0.1,0.2]"))
        con.commit()
    finally:
        con.close()

    (root / "pkg" / "api.py").unlink()
    cw.index_codebase(root)

    con = cw._db()
    try:
        n = con.execute(
            "SELECT COUNT(*) FROM node_vec WHERE codebase=? AND path=?",
            (key, "pkg/api.py")).fetchone()[0]
    finally:
        con.close()
    assert n == 0, "a deleted file's embedding rows were not pruned"


def test_structure_algo_bump_forces_a_full_reparse(repo, monkeypatch):
    """`structure_algo` is the fast-path's own validity generation: a bump means
    the resolver changed, so trusting old cached extracts would silently serve a
    wrong answer instead of an absent one."""
    root, key = repo
    cw.index_codebase(root, display="proj")
    monkeypatch.setattr(cw, "_STRUCTURE_ALGO", cw._STRUCTURE_ALGO + 1, raising=False)
    rep = cw.index_codebase(root)
    assert rep["parsed"] == rep["files"] > 0, \
        "a resolver-generation bump did not force a full reparse"

    con = cw._db()
    try:
        stored = con.execute(
            "SELECT structure_algo FROM codebases WHERE codebase=?", (key,)).fetchone()[0]
    finally:
        con.close()
    assert stored == cw._STRUCTURE_ALGO


def test_deleted_file_cache_row_is_pruned_even_on_an_algo_mismatch_run(repo, monkeypatch):
    """A run that bumps structure_algo forces every file through the reparse
    path (cached={}), but staleness pruning must still see the TRUE file_extract
    row set — otherwise a file deleted in the same run that bumped the resolver
    generation keeps its cache row forever, one run later than every other
    deletion."""
    root, key = repo
    cw.index_codebase(root, display="proj")
    (root / "pkg" / "api.py").unlink()

    monkeypatch.setattr(cw, "_STRUCTURE_ALGO", cw._STRUCTURE_ALGO + 1, raising=False)
    rep = cw.index_codebase(root)
    assert rep["parsed"] == rep["files"], "test setup didn't actually force a full reparse"

    con = cw._db()
    try:
        n = con.execute(
            "SELECT COUNT(*) FROM file_extract WHERE codebase=? AND path=?",
            (key, "pkg/api.py")).fetchone()[0]
    finally:
        con.close()
    assert n == 0, "the deleted file's cache row survived the algo-mismatch run"


def test_a_vanished_root_never_wipes_the_index(repo):
    """Pre-existing guard, re-asserted because the cache adds a second thing
    that a bad walk could destroy."""
    root, key = repo
    cw.index_codebase(root, display="proj")
    rep = cw.index_codebase(root.parent / "does-not-exist")
    assert rep.get("error")
    con = cw._db()
    try:
        assert con.execute("SELECT COUNT(*) FROM nodes WHERE codebase=?",
                           (key,)).fetchone()[0] > 0
    finally:
        con.close()

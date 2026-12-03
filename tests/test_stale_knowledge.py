"""Deleted code must stop being served as live advice.

STALE CODE and STALE KNOWLEDGE are different failures with different fixes, and
this file is about the second. Stale code is drift between the graph and your
checkout — covered in test_hosted_gateway.py, and the answer there is to SAY so.
Stale knowledge is the graph asserting something that is no longer true of any
checkout, and no caveat repairs it: the fact itself has to go.

Found by a pre-launch probe, not by reasoning about the code. A file deleted
months earlier kept its co-change partners, so an agent asking about a surviving
file was told, about a path that is not on disk:

    "changed together in 31 commits — historically coupled; editing one often
     requires editing the other"

and the deleted file also appeared in the computed architecture, because
_file_graph derives its file universe from edge ENDPOINTS rather than from the
node table.

Why co-change specifically is the expensive place for this: CLAUDE.md sells it as
"the highest-value edge in the graph, because an agent cannot discover it by
reading code" — which also means an agent cannot CHECK it by reading code. Every
other answer a graph gives can be sanity-checked against the source. This one is
taken on trust, so a wrong one is spent, not caught.
"""
import subprocess

import pytest

from core import novgraph as cw


@pytest.fixture
def deleting_repo(tmp_path, monkeypatch):
    """A repo where two files earn a co-change edge, then one is deleted."""
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "cw.db", raising=False)
    root = tmp_path / "proj"
    root.mkdir()

    def git(*a):
        subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)

    for name, body in {
        "hub.py": "from leaf import work\nfrom twin import pair\ndef run(): return work()+pair()\n",
        "leaf.py": "def work(): return 1\n",
        "twin.py": "def pair(): return 2\n",
        "orphan.py": "def alone_symbol(): return 3\n",
    }.items():
        (root / name).write_text(body, encoding="utf-8")
    git("init")
    git("config", "user.email", "t@t")
    git("config", "user.name", "T")
    git("add", "-A")
    git("commit", "-m", "first")

    # Earn the edge. Below _rebuild_cochange's min_weight this is noise, not
    # coupling, and the graph is right to ignore it.
    for i in range(30):
        for name in ("leaf.py", "twin.py"):
            with (root / name).open("a", encoding="utf-8") as fh:
                fh.write(f"# t{i}\n")
        git("add", "-A")
        git("commit", "-m", f"paired {i}")

    key = cw._codebase_key(root)
    cw.index_codebase(root, display="proj")
    cw.backfill_whys(root, limit=300)
    return root, key, git


def _live(key):
    con = cw._db()
    try:
        return {r[0] for r in con.execute(
            "SELECT path FROM nodes WHERE codebase=? AND kind='file'", (key,))}
    finally:
        con.close()


def _edges(key, typ=None):
    con = cw._db()
    try:
        q = "SELECT src,dst,type FROM edges WHERE codebase=?"
        a = [key]
        if typ:
            q += " AND type=?"
            a.append(typ)
        return con.execute(q, a).fetchall()
    finally:
        con.close()


def test_the_edge_is_earned_before_the_file_is_deleted(deleting_repo):
    """Guards the rest of this file: if no co-change edge ever existed, every
    assertion below would pass against a graph that simply has no edges."""
    _, key, _ = deleting_repo
    co = _edges(key, "co_change")
    assert co, "no co-change edge was earned, so the deletion tests prove nothing"
    assert any("twin.py" in (s, d) for s, d, _ in co)


def test_a_deleted_file_stops_being_offered_as_live_coupling(deleting_repo):
    """The bug, at the altitude an agent meets it."""
    root, key, git = deleting_repo
    git("rm", "twin.py", "orphan.py")
    git("commit", "-m", "delete twin.py and orphan.py")
    cw.index_codebase(root, display="proj")
    cw.backfill_whys(root, limit=300)

    live = _live(key)
    assert "twin.py" not in live and "orphan.py" not in live

    from core import novgraph_tools as T
    cw.set_active_root(str(root))
    for tool, kw in (("connections", {"target": "leaf.py"}),
                     ("impact", {"target": "leaf.py"}),
                     ("overview", {}),
                     ("graph", {"focus": "leaf.py"}),
                     ("summary", {})):
        out = T.call(tool, {"codebase": key, **kw})
        for gone in ("twin.py", "orphan.py"):
            assert gone not in out, (
                f"`{tool}` still names {gone}, which is not on disk. "
                "co-change phrases itself as 'editing one often requires editing "
                "the other' — an instruction to edit nothing.")


def test_history_still_remembers_the_deleted_file(deleting_repo):
    """The counterweight, and the reason the fix is a filter and not a delete.

    A why is true forever: those commits DID touch twin.py. Pruning history to
    fix a staleness problem it does not cause would trade a wrong answer for a
    missing one — and the append-only tier is deliberately never called stale.
    """
    root, key, git = deleting_repo
    git("rm", "twin.py")
    git("commit", "-m", "delete twin.py")
    cw.index_codebase(root, display="proj")
    cw.backfill_whys(root, limit=300)

    con = cw._db()
    try:
        n = con.execute("SELECT COUNT(*) FROM whys WHERE codebase=? AND files LIKE ?",
                        (key, "%twin.py%")).fetchone()[0]
        changed = con.execute(
            "SELECT COUNT(*) FROM edges WHERE codebase=? AND type='changed' AND dst=?",
            (key, "twin.py")).fetchone()[0]
    finally:
        con.close()
    assert n > 0, "the why-feed forgot a commit that really happened"
    assert changed > 0, ("the update->file history edges were pruned; they are the "
                         "append-only tier and are already kept out of the "
                         "architecture by the pseudo-node guard")


def test_pruning_never_runs_against_an_unindexed_codebase(tmp_path, monkeypatch):
    """The guard that stops the fix from being worse than the bug.

    backfill_whys can run before any index — a fresh clone syncs history first.
    An empty node table means "not indexed yet", NOT "every file was deleted", so
    a prune that trusted it would wipe the entire edge set on first sync.
    """
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "cw.db", raising=False)
    con = cw._db()
    try:
        key = "no-such-codebase"
        con.execute("INSERT INTO edges(codebase,src,dst,type,weight,source) "
                    "VALUES(?,?,?,?,?,?)", (key, "a.py", "b.py", "co_change", 5, "git"))
        con.commit()
        removed = cw._prune_orphan_edges(con, key)
        assert removed == 0, "pruned against an empty node table"
        assert con.execute("SELECT COUNT(*) FROM edges WHERE codebase=?",
                           (key,)).fetchone()[0] == 1
    finally:
        con.close()


def test_a_returning_file_gets_its_coupling_back(deleting_repo):
    """The fix removes a CLAIM, never a fact — so it must be self-healing.

    Co-change is recomputed from the why-set on every history change, so a file
    that comes back (a revert, a branch switch) is coupled again on the next
    sync. If this failed, the prune would be quietly destroying earned signal.
    """
    root, key, git = deleting_repo
    body = (root / "twin.py").read_text(encoding="utf-8")
    git("rm", "twin.py")
    git("commit", "-m", "delete twin.py")
    cw.index_codebase(root, display="proj")
    cw.backfill_whys(root, limit=300)
    assert not [e for e in _edges(key, "co_change") if "twin.py" in (e[0], e[1])]

    (root / "twin.py").write_text(body, encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "bring twin.py back")
    cw.index_codebase(root, display="proj")
    cw.backfill_whys(root, limit=300)

    assert "twin.py" in _live(key)
    assert [e for e in _edges(key, "co_change") if "twin.py" in (e[0], e[1])], (
        "the coupling did not come back, so the prune destroyed earned history "
        "rather than hiding a claim about a file that was gone")


def test_an_edge_to_a_deleted_symbol_in_a_surviving_file_is_pruned(deleting_repo):
    """The same bug one level down, and the version that actually accumulates.

    Checking only the part before '#' fixed files and left symbols: a function
    deleted from a file that SURVIVES kept every edge pointing at it. Static
    edges are rebuilt on each index so they self-correct — but the LLM-inferred
    ontology deliberately survives a reindex in order to grow, so those pile up
    for the life of the install. This repo's own graph carried one:
    `api_server.py#_bridge_chat_stream orchestrates nexus/agent.py#Nexus`,
    naming a function that had been deleted.

    Asserted in both directions, because a prune that removed the live edge too
    would "pass" the staleness check by destroying the feature.
    """
    root, key, git = deleting_repo
    (root / "leaf.py").write_text(
        "def work(): return 1\ndef going_away(): return 2\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "add going_away")
    cw.index_codebase(root, display="proj")

    con = cw._db()
    try:
        for dst in ("leaf.py#going_away", "leaf.py#work"):
            con.execute("INSERT OR IGNORE INTO edges"
                        "(codebase,src,dst,type,weight,source) VALUES(?,?,?,?,?,?)",
                        (key, "hub.py#run", dst, "orchestrates", 1, "inferred"))
        con.commit()
    finally:
        con.close()

    (root / "leaf.py").write_text("def work(): return 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "delete going_away, keep the file")
    cw.index_codebase(root, display="proj")

    remaining = {d for _, d, _ in _edges(key) if d.startswith("leaf.py#")}
    assert "leaf.py#going_away" not in remaining, (
        "an inferred edge still points at a symbol that no longer exists")
    assert "leaf.py#work" in remaining, (
        "the prune removed a live symbol edge — it is destroying the inferred "
        "ontology rather than trimming it")
    assert "leaf.py" in _live(key), "the file itself must survive for this to test anything"


def test_symbols_are_only_judged_where_extraction_succeeded(tmp_path, monkeypatch):
    """The guard that keeps the symbol prune from eating unparsed languages.

    A file the extractor cannot read has ZERO symbol nodes, which means "not
    known", not "has no symbols". Without this, every symbol edge into such a
    file reads as stale and the whole inferred ontology for that language is
    deleted on the next index.

    Set up directly rather than through a real file, because "which languages
    does the extractor parse" is a moving target: an earlier version of this test
    used a .rb file and SKIPPED once the extractor learned Ruby, which protects
    nobody. The condition under test is "a file node with no symbol nodes", so
    that is what it builds.
    """
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "cw.db", raising=False)
    key = "synthetic-codebase"
    con = cw._db()
    try:
        # parsed.py has symbols; opaque.bin is a file the extractor never read.
        con.execute("INSERT INTO nodes(codebase,kind,path,name) VALUES(?,?,?,?)",
                    (key, "file", "parsed.py", ""))
        con.execute("INSERT INTO nodes(codebase,kind,path,name) VALUES(?,?,?,?)",
                    (key, "function", "parsed.py", "known"))
        con.execute("INSERT INTO nodes(codebase,kind,path,name) VALUES(?,?,?,?)",
                    (key, "file", "opaque.bin", ""))
        for dst in ("parsed.py#known", "parsed.py#vanished", "opaque.bin#unknowable"):
            con.execute("INSERT INTO edges(codebase,src,dst,type,weight,source) "
                        "VALUES(?,?,?,?,?,?)",
                        (key, "parsed.py#known", dst, "orchestrates", 1, "inferred"))
        con.commit()

        cw._prune_orphan_edges(con, key)
        left = {d for (d,) in con.execute(
            "SELECT dst FROM edges WHERE codebase=?", (key,))}
    finally:
        con.close()

    assert "parsed.py#vanished" not in left, (
        "a symbol edge into a PARSED file survived even though the symbol is gone")
    assert "parsed.py#known" in left, "a live symbol edge was pruned"
    assert "opaque.bin#unknowable" in left, (
        "a symbol edge into a file with no extracted symbols was pruned; zero "
        "symbol nodes means 'not known', not 'no symbols'")

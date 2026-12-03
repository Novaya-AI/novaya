"""
Codewiki hardening + graph depth. Proves (a) the indexer is safe on arbitrary
codebases — generated/vendored noise excluded, one bad file never aborts a run,
a vanished root never wipes the stored index — and (b) the knowledge graph got
deeper: relative imports, src-layout, call-site weights, overrides edges,
same-class call resolution, and circular-dependency detection in the consensus.
"""
from __future__ import annotations

import pytest

import core.novgraph as cw


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "cw.db", raising=False)
    return tmp_path


def _edges(root):
    key = cw._codebase_key(root)
    con = cw._db()
    try:
        return {(s, d, t): w for s, d, t, w in con.execute(
            "SELECT src,dst,type,weight FROM edges WHERE codebase=?", (key,)).fetchall()}
    finally:
        con.close()


# ── graph depth ───────────────────────────────────────────────────────────────

def test_nested_handlers_are_scoped_and_calls_have_one_owner(db, tmp_path):
    root = tmp_path / "nested"
    root.mkdir()
    (root / "api.py").write_text(
        "def validate():\n    pass\n"
        "def mount():\n"
        "    async def tools_call():\n        validate()\n"
        "    return tools_call()\n"
        "def other():\n"
        "    def tools_call():\n        pass\n"
        "    return tools_call()\n", encoding="utf-8")
    ext = cw._extract_python(root / "api.py", root)
    names = {s["name"] for s in ext["symbols"]}
    assert {"mount.tools_call", "other.tools_call"} <= names
    assert "tools_call" not in names
    assert ("mount", "validate") not in ext["calls"]
    cw.index_codebase(root, display="nested")
    edges = _edges(root)
    assert ("api.py#mount", "api.py#mount.tools_call", "calls") in edges
    assert ("api.py#other", "api.py#other.tools_call", "calls") in edges
    assert ("api.py#mount.tools_call", "api.py#validate", "calls") in edges


def test_unknown_receivers_do_not_invent_cross_file_calls(db, tmp_path):
    root = tmp_path / "receivers"
    root.mkdir()
    (root / "api.py").write_text(
        "import worker as w\ndef run(client):\n    client.poll()\n    w.execute()\n",
        encoding="utf-8")
    (root / "worker.py").write_text(
        "def poll():\n    pass\ndef execute():\n    pass\n", encoding="utf-8")
    cw.index_codebase(root, display="receivers")
    edges = _edges(root)
    assert ("api.py#run", "worker.py#execute", "calls") in edges
    assert ("api.py#run", "worker.py#poll", "calls") not in edges

def test_relative_imports_form_edges(db, tmp_path):
    root = tmp_path / "p1"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "db.py").write_text("def connect(url):\n    return url\n", encoding="utf-8")
    (root / "pkg" / "auth.py").write_text(
        "from .db import connect\n"
        "from . import db\n"
        "def login(u):\n    return connect(u)\n", encoding="utf-8")
    cw.index_codebase(root, display="p1")
    e = _edges(root)
    assert ("pkg/auth.py", "pkg/db.py", "imports") in e
    assert ("pkg/auth.py", "pkg/db.py#connect", "imports_symbol") in e
    # the relative from-import also resolves the call graph
    assert ("pkg/auth.py#login", "pkg/db.py#connect", "calls") in e


def test_src_layout_imports_resolve(db, tmp_path):
    root = tmp_path / "p2"
    (root / "src" / "app").mkdir(parents=True)
    (root / "src" / "app" / "y.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (root / "src" / "app" / "x.py").write_text(
        "from app.y import f\n"
        "def g():\n    return f()\n", encoding="utf-8")
    cw.index_codebase(root, display="p2")
    e = _edges(root)
    assert ("src/app/x.py", "src/app/y.py", "imports") in e
    assert ("src/app/x.py#g", "src/app/y.py#f", "calls") in e


def test_call_site_counts_become_edge_weight(db, tmp_path):
    root = tmp_path / "p3"
    root.mkdir()
    (root / "util.py").write_text("def h():\n    return 1\n", encoding="utf-8")
    (root / "main.py").write_text(
        "from util import h\n"
        "def run():\n    return h() + h() + h()\n", encoding="utf-8")
    cw.index_codebase(root, display="p3")
    e = _edges(root)
    assert e[("main.py#run", "util.py#h", "calls")] == 3


def test_overrides_edges_and_reverse_label(db, tmp_path):
    root = tmp_path / "p4"
    root.mkdir()
    (root / "base.py").write_text(
        "class Base:\n"
        "    def run(self):\n        return 0\n"
        "    def only_base(self):\n        return 1\n", encoding="utf-8")
    (root / "child.py").write_text(
        "from base import Base\n"
        "class Child(Base):\n"
        "    def run(self):\n        return 2\n", encoding="utf-8")
    cw.index_codebase(root, display="p4")
    e = _edges(root)
    assert ("child.py#Child.run", "base.py#Base.run", "overrides") in e
    assert ("child.py#Child.only_base", "base.py#Base.only_base", "overrides") not in e
    conn = cw.get_connections("Base.run", codebase="p4")
    assert "overridden_by" in conn["groups"]


def test_same_class_call_resolves_despite_ambiguity(db, tmp_path):
    root = tmp_path / "p5"
    root.mkdir()
    # 'helper' exists on two classes in the same file — previously ambiguous
    # (dropped); the caller's own class now wins.
    (root / "m.py").write_text(
        "class A:\n"
        "    def helper(self):\n        return 1\n"
        "    def run(self):\n        return self.helper()\n"
        "class B:\n"
        "    def helper(self):\n        return 2\n", encoding="utf-8")
    cw.index_codebase(root, display="p5")
    e = _edges(root)
    assert ("m.py#A.run", "m.py#A.helper", "calls") in e
    assert ("m.py#A.run", "m.py#B.helper", "calls") not in e


def test_consensus_reports_dependency_cycles(db, tmp_path):
    root = tmp_path / "p6"
    root.mkdir()
    (root / "a.py").write_text("import b\ndef fa():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text("import c\ndef fb():\n    return 1\n", encoding="utf-8")
    (root / "c.py").write_text("import a\ndef fc():\n    return 1\n", encoding="utf-8")
    (root / "leaf.py").write_text("import a\ndef fl():\n    return 1\n", encoding="utf-8")
    cw.index_codebase(root, display="p6")
    c = cw.get_consensus(codebase="p6")
    assert c["cycles"] and c["cycles"][0]["size"] == 3
    assert set(c["cycles"][0]["files"]) == {"a.py", "b.py", "c.py"}
    assert "Circular dependencies" in cw._fmt_consensus(c)


def test_js_require_and_reexport_edges(db, tmp_path):
    if cw._ts_parser("javascript") is None:
        pytest.skip("tree-sitter JS grammar not installed")
    root = tmp_path / "p7"
    root.mkdir()
    (root / "util.js").write_text("function h(x){ return x; }\nmodule.exports = { h };\n",
                                  encoding="utf-8")
    (root / "mod.js").write_text("export function m(){ return 1; }\n", encoding="utf-8")
    (root / "main.js").write_text(
        "const { h } = require('./util');\n"
        "export { m } from './mod';\n"
        "function go(){ return h(1); }\n", encoding="utf-8")
    cw.index_codebase(root, display="p7")
    e = _edges(root)
    assert ("main.js", "util.js", "imports") in e     # CommonJS require
    assert ("main.js", "mod.js", "imports") in e      # ESM re-export


# ── fundamental node understanding (the deep contract of every node) ─────────

def _logic_of(root, path, name):
    key = cw._codebase_key(root)
    con = cw._db()
    try:
        row = con.execute("SELECT logic FROM nodes WHERE codebase=? AND path=? AND name=?",
                          (key, path, name)).fetchone()
    finally:
        con.close()
    return cw._loads(row[0]) if row and row[0] else {}


def test_transitive_effects_reach_callers(db, tmp_path):
    root = tmp_path / "d1"
    root.mkdir()
    (root / "store.py").write_text(
        "def save(x):\n"
        "    open('f', 'w').write(x)\n", encoding="utf-8")
    (root / "api.py").write_text(
        "from store import save\n"
        "def wrapper(x):\n    return save(x)\n"
        "def top(x):\n    return wrapper(x)\n", encoding="utf-8")
    cw.index_codebase(root, display="d1")
    # wrapper's own body is effect-free, but it IS a file-toucher via save —
    # and top inherits it two hops up the call chain.
    assert "file" in _logic_of(root, "api.py", "wrapper").get("effects_transitive", [])
    assert "file" in _logic_of(root, "api.py", "top").get("effects_transitive", [])
    assert "file" in _logic_of(root, "store.py", "save").get("effects", [])


def test_instantiation_pulls_constructor_effects(db, tmp_path):
    root = tmp_path / "d2"
    root.mkdir()
    (root / "svc.py").write_text(
        "import sqlite3\n"
        "class Store:\n"
        "    def __init__(self, p):\n"
        "        self.con = sqlite3.connect(p)\n"
        "        self.con.execute('CREATE TABLE t(x)')\n"
        "def make():\n    return Store(':memory:')\n", encoding="utf-8")
    cw.index_codebase(root, display="d2")
    assert "db" in _logic_of(root, "svc.py", "make").get("effects_transitive", [])


def test_class_state_shape(db, tmp_path):
    root = tmp_path / "d3"
    root.mkdir()
    (root / "m.py").write_text(
        "class Session:\n"
        "    limit: int = 5\n"
        "    def __init__(self, user):\n"
        "        self.user = user\n"
        "        self.token = None\n"
        "    def refresh(self):\n"
        "        self.expires = 60\n", encoding="utf-8")
    cw.index_codebase(root, display="d3")
    lg = _logic_of(root, "m.py", "Session")
    assert {"user", "token", "expires", "limit"} <= set(lg.get("state", []))
    assert "state:" in cw._fmt_logic(lg)


def test_js_symbols_carry_logic(db, tmp_path):
    if cw._ts_parser("javascript") is None:
        pytest.skip("tree-sitter JS grammar not installed")
    root = tmp_path / "d4"
    root.mkdir()
    (root / "api.js").write_text(
        "export async function load(url){\n"
        "  const r = await fetch(url);\n"
        "  if (!r.ok) { console.error('boom'); }\n"
        "  return r.json();\n"
        "}\n"
        "export const pick = (a, b) => a || b;\n", encoding="utf-8")
    cw.index_codebase(root, display="d4")
    lg = _logic_of(root, "api.js", "load")
    assert lg.get("async") is True
    assert "network" in lg.get("effects", []) and "console" in lg.get("effects", [])
    assert lg.get("params") == ["url"]
    assert lg.get("complexity", 0) >= 2                  # the if-branch counted
    assert _logic_of(root, "api.js", "pick").get("effects") == []


def test_consensus_layers_files_by_depth(db, tmp_path):
    root = tmp_path / "d5"
    root.mkdir()
    (root / "c.py").write_text("def fc():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text("import c\ndef fb():\n    return c.fc()\n", encoding="utf-8")
    (root / "a.py").write_text("import b\ndef fa():\n    return b.fb()\n", encoding="utf-8")
    cw.index_codebase(root, display="d5")
    layers = cw.get_consensus(codebase="d5")["layers"]
    at = {f: lay["level"] for lay in layers for f in lay["files"]}
    assert at["c.py"] == 0 and at["b.py"] == 1 and at["a.py"] == 2
    assert "Layering" in cw._fmt_consensus(cw.get_consensus(codebase="d5"))


def test_layers_condense_cycles(db, tmp_path):
    root = tmp_path / "d6"
    root.mkdir()
    (root / "x.py").write_text("import y\ndef fx():\n    return 1\n", encoding="utf-8")
    (root / "y.py").write_text("import x\ndef fy():\n    return 1\n", encoding="utf-8")
    (root / "top.py").write_text("import x\ndef ft():\n    return 1\n", encoding="utf-8")
    cw.index_codebase(root, display="d6")
    layers = cw.get_consensus(codebase="d6")["layers"]
    at = {f: lay["level"] for lay in layers for f in lay["files"]}
    assert at["x.py"] == at["y.py"] == 0        # the cycle is ONE unit at the bottom
    assert at["top.py"] == 1


def test_fmt_logic_renders_deep_contract():
    lg = {"role": "io", "effects": ["file"], "effects_transitive": ["db", "file", "network"]}
    out = cw._fmt_logic(lg)
    assert "effects: file" in out
    assert "touches via calls: db, network" in out       # own effects not repeated


# ── robustness on arbitrary codebases ────────────────────────────────────────

def test_generated_and_vendored_files_excluded(db, tmp_path):
    root = tmp_path / "p8"
    (root / "vendor").mkdir(parents=True)
    (root / "pkg.egg-info").mkdir()
    root.joinpath("app.min.js").write_text("var a=1;", encoding="utf-8")
    root.joinpath("blob.js").write_text("x" * 9000 + "\n", encoding="utf-8")   # one huge line
    (root / "vendor" / "lib.py").write_text("def v():\n    return 1\n", encoding="utf-8")
    (root / "pkg.egg-info" / "meta.py").write_text("def e():\n    return 1\n", encoding="utf-8")
    (root / "real.py").write_text("def keep():\n    return 1\n", encoding="utf-8")
    rep = cw.index_codebase(root, display="p8")
    assert rep["files"] == 1
    paths = {f["path"] for f in cw.get_map(codebase="p8")["files"]}
    assert paths == {"real.py"}


def test_missing_root_never_wipes_index(db, tmp_path):
    import shutil
    root = tmp_path / "p9"
    root.mkdir()
    (root / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    assert cw.index_codebase(root, display="p9")["files"] == 1
    shutil.rmtree(root)
    rep = cw.index_codebase(root, display="p9")
    assert rep.get("error") and rep["files"] == 0
    # stored knowledge intact
    assert {f["path"] for f in cw.get_map(codebase="p9")["files"]} == {"a.py"}


def test_broken_extractor_output_degrades_per_file(db, tmp_path, monkeypatch):
    root = tmp_path / "p10"
    root.mkdir()
    (root / "bad.py").write_text("def b():\n    return 1\n", encoding="utf-8")
    (root / "good.py").write_text("def g():\n    return 1\n", encoding="utf-8")
    real = cw._extract_python

    def flaky(path, r=None):
        if path.name == "bad.py":
            raise RuntimeError("boom")
        return real(path, r)

    monkeypatch.setitem(cw._NODE_EXTRACTORS, ".py", flaky)
    rep = cw.index_codebase(root, display="p10")
    assert rep["files"] == 2                        # bad.py still indexed as a file
    names = {s["name"] for f in cw.get_map(codebase="p10")["files"] for s in f["symbols"]}
    assert "g" in names and "b" not in names        # only the bad file lost symbols


def test_file_cap_truncates_instead_of_hanging(db, tmp_path, monkeypatch):
    monkeypatch.setattr(cw, "_MAX_FILES", 3, raising=False)
    root = tmp_path / "p11"
    root.mkdir()
    for i in range(6):
        (root / f"f{i}.py").write_text(f"def f{i}():\n    return {i}\n", encoding="utf-8")
    rep = cw.index_codebase(root, display="p11")
    assert rep["files"] == 3 and rep.get("truncated") is True


def test_working_tree_reports_uncommitted_delta(db, tmp_path):
    import subprocess
    root = tmp_path / "wt"
    root.mkdir()

    def git(*a):
        return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)

    if git("init").returncode != 0:
        pytest.skip("git not available")
    git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (root / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    git("add", "-A"); git("commit", "-m", "base")

    assert cw.working_tree(root) == {"dirty": False, "files": 0}   # clean tree

    (root / "a.py").write_text("def f():\n    return 2\n\ndef g():\n    return 3\n",
                               encoding="utf-8")                    # modified
    (root / "new.py").write_text("X = 1\n", encoding="utf-8")       # untracked
    w = cw.working_tree(root)
    assert w["dirty"] is True and w["files"] == 2
    assert w["changed"] == 1 and w["untracked"] == 1
    assert w["insertions"] >= 3 and w["deletions"] >= 1
    assert w["top"][0]["path"] == "a.py"
    assert "new.py" in w["untracked_files"]


def test_a_byte_order_mark_does_not_erase_a_files_symbols(tmp_path):
    """REGRESSION, and a total one: a BOM-saved Python file contributed ZERO
    symbols to the graph.

    read_text(encoding="utf-8") leaves a leading BOM in the string as a literal
    U+FEFF, ast.parse rejects that as a SyntaxError, and _extract_python catches
    every exception and returns an empty result. So the file was indexed, listed,
    counted — and silently empty. Found on cli/interface.py: ten top-level defs,
    nothing in the graph, no error anywhere. Some Windows editors save this way
    by default, so it is not exotic.

    utf-8-sig strips the BOM when present and is identical to utf-8 when not.
    """
    src = "def visible_function():\n    return 1\n\nclass VisibleClass:\n    pass\n"
    plain, bom = tmp_path / "plain.py", tmp_path / "bom.py"
    plain.write_text(src, encoding="utf-8")
    bom.write_text(src, encoding="utf-8-sig")
    assert bom.read_bytes()[:3] == b"\xef\xbb\xbf", "fixture is not actually BOM-encoded"

    names = lambda p: sorted(s["name"] for s in cw._extract_python(p)["symbols"])
    assert names(plain) == ["VisibleClass", "visible_function"]
    assert names(bom) == names(plain), "a BOM silently emptied the file's symbols"

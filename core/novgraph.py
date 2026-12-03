"""
Codewiki — Nexus's native, queryable understanding of YOUR codebase.

The differentiator vs GitHub: GitHub stores the *what* (diffs, PRs) and meters
access. Codewiki stores the *structure* AND the *why* behind every change, on
your own infra, with no rate limiter between the agent and your code. It is a
TOOL the model consults by choice (codewiki_fetch / codewiki_why), never a gate
the agent is forced through — and it is surfaced VISIBLY in the dashboard
(Codewiki panel), the way Pulse surfaces events.

Storage: SQLite (FTS5) at ~/.codewiki/codewiki.db — the same boring, agent-readable
pattern as InfoWiki. Two layers:
  • structure — file/symbol nodes (modules, functions, classes) + one-line summaries
  • why       — a why-record per commit {intent, reasoning, why, files, affects}

Idle philosophy: the reflection daemon builds/refreshes this by READING only —
indexing and summarizing while you're away. It never mutates your code. Active
work is the only thing that touches code; it consults the codewiki via tools.
This slice does no LLM calls during indexing (fast + free); summaries come from
docstrings/signatures. LLM enrichment during idle is a later slice.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

# The memory layer's home is USER-LEVEL, not inside this repo: codewiki is
# agent-agnostic infrastructure (Claude Code / Codex / Nexus all read and write
# it), so it must survive this repo moving — and live outside OneDrive-synced
# folders, where SQLite-WAL + cloud sync is a known lock/corruption hazard.
# Override with CODEWIKI_HOME (a directory).
_DB_PATH = Path(os.getenv("CODEWIKI_HOME", "") or (Path.home() / ".codewiki")) / "codewiki.db"
_DEFAULT_DB_PATH = _DB_PATH
_LEGACY_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "codewiki.db"


# ── the graph is ACCOUNT-scoped ─────────────────────────────────────────────
# Two accounts on one machine have different repos in action. Before this, the
# graph was one machine-global file, so a second account signing in was shown
# every codebase the first had indexed — already-established repositories
# appearing as if they were theirs.
#
# WHY THIS CAN BE PULLED RATHER THAN PUSHED, unlike set_active_root(). The
# workspace is a per-call fact with no durable answer, so it is pushed down. An
# account is the opposite: it is written to ~/.codewiki/identity.json by
# whoever signed in, and core/accounts.CURRENT_USER carries it per request. A
# pushed account would mean every caller that forgot to push silently fell back
# to the shared file — which is the exact defect being fixed, so the safe
# default has to be isolation, with the explicit override on top.
#
# Both sources agree by construction: identity.account_id and
# accounts.account_id are both sha256(lowercased email)[:16], and identity.py
# says so in its own docstring because they are compared across process
# boundaries.
_ACCOUNT_CACHE: dict[str, str] = {}


def _dashboard_ping(kind: str, **fields) -> None:
    """Tell open dashboard tabs this graph changed. Best-effort: a missing
    live-bus (standalone without the module, tests) must never fail an index."""
    try:
        from core.dashboard_live import emit
        emit(kind, **fields)
    except Exception:
        pass


def _current_account() -> str:
    """The account this process is acting for, or '' when nobody is signed in.

    Request identity first: a long-lived server serves many accounts in one
    process, so the per-request contextvar is authoritative there. identity.json
    second: the CLI is a fresh process with no request context, and that file is
    the only thing that knows who it belongs to.

    A NEW signed-in account starts empty. Falling through to identity.json when
    a request IS authenticated would be wrong; falling through when the
    contextvar exists but is None (unsigned HTTP) must also not inherit the
    previous occupant's machine login on a gated install.
    """
    try:
        from core import accounts
        names = [n for n in dir(accounts) if n.startswith("CURRENT") and n.endswith("USER")]
        ctx = getattr(accounts, names[0]) if names else None
        if ctx is not None:
            u = ctx.get()
            if u:
                ident = getattr(accounts, "account_id")
                return ident(u) or ""
            # Unsigned request: do not inherit identity.json on a gated install.
            gates = [n for n in dir(accounts)
                     if "login" in n.lower() and "required" in n.lower()]
            gate = getattr(accounts, gates[0], None) if gates else None
            if callable(gate) and gate():
                return ""
    except Exception:
        pass
    try:
        from core import identity
        fns = [n for n in dir(identity) if n.startswith("current_account")]
        for name in fns:
            fn = getattr(identity, name, None)
            if callable(fn):
                return fn() or ""
    except Exception:
        pass
    return ""


def _db_path() -> Path:
    """The database this call should open.

    An EXPLICIT redirect wins outright — tests monkeypatch `_DB_PATH` (29 files
    do) and `_spawn_refresh` hands the resolved path to its worker, which must
    open the same file the parent did rather than re-resolving in a process
    that has no request context. Same `!= _DEFAULT_DB_PATH` idiom
    `_migrate_legacy_db` already uses for "someone redirected this".

    Unsigned installs keep the single-file layout they have today: with no
    account there is one user, and inventing a sandbox for them would orphan
    every existing graph for no gain.

    A NEW ACCOUNT STARTS EMPTY, and that is the point rather than an omission.
    Memory is account-specific, not device-specific, so signing in for the first
    time must show NO codebases — which repos to index is the user's choice,
    made per account.

    An earlier version adopted the machine's legacy graph into the first account
    that signed in, to preserve a why-feed assumed irreplaceable. Measured on a
    real install, that was wrong twice: of 574 whys only 44 carried recorded
    reasoning — the rest are backfilled from `git log` by backfill_whys() and
    return on any re-index — while adoption also handed the account 15 scratch
    codebases left by test runs, putting it past the 5-codebase plan limit
    before the user had chosen anything. Inheriting 194,000 nodes of noise to
    save 44 rows is a bad trade. The old file is left on disk, untouched and
    unreferenced: nothing is deleted, it simply belongs to nobody.
    """
    if _DB_PATH != _DEFAULT_DB_PATH:
        return _DB_PATH
    aid = _current_account()
    if not aid:
        return _DB_PATH
    hit = _ACCOUNT_CACHE.get(aid)
    if hit:
        return Path(hit)
    p = _DB_PATH.parent / "accounts" / aid / "codewiki.db"
    _ACCOUNT_CACHE[aid] = str(p)
    return p


# Directories never worth indexing — noise, vendored, or generated.
_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv", "env",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
    ".next", ".idea", ".vscode", "data", "browser_cache", "browser_profiles",
    "screenshots", "web_sessions", ".gstack", "design_bundle", "design_extracted",
    # vendored / generated trees common on arbitrary codebases
    "vendor", "third_party", "target", ".tox", ".nox", ".cache", ".svn", ".hg",
    "coverage", "htmlcov", ".terraform", "Pods", "bower_components", ".gradle",
    "site-packages", ".eggs",
}
_CODE_EXTS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".rb",
    ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".hh", ".cs", ".php", ".swift", ".kt",
    ".kts", ".scala", ".lua",
    ".sql", ".sh", ".yaml", ".yml", ".toml", ".md", ".html", ".css",
}
_MAX_FILE_BYTES = 1_500_000   # skip giant generated blobs
_MAX_FILES = 20_000           # hard cap per index run — a stray "index my home dir"
                              # or a monorepo can't hang the daemon; report truncated
# Bump when call/import resolution changes. Fast-path skip is invalid across a bump.
_STRUCTURE_ALGO = 2
_MAX_LINE_CHARS = 5000        # any single line longer than this ⇒ minified/generated
_GENERATED_NAME_RE = re.compile(r"(\.min\.(js|css)$|[-.]bundle\.js$|\.pb\.(go|py|js)$)", re.I)

def _looks_generated(fp: Path) -> bool:
    """Cheap detector for minified / generated / binary-ish files. Human-written
    code essentially never has 5000-char lines or NUL bytes; bundles and protobuf
    output do. Indexing them poisons the graph (giant fake 'symbols', bogus
    co-change hubs) — safer to leave them out entirely."""
    if _GENERATED_NAME_RE.search(fp.name):
        return True
    try:
        with fp.open("rb") as f:
            chunk = f.read(65536)
    except Exception:
        return True                     # unreadable → not indexable anyway
    if b"\x00" in chunk:
        return True
    longest = max((len(line) for line in chunk.split(b"\n")), default=0)
    return longest > _MAX_LINE_CHARS


# ── DB ───────────────────────────────────────────────────────────────────────

def _migrate_legacy_db() -> None:
    """One-time move of the pre-standalone DB (repo-local data/codewiki.db) to
    the user-level home. Uses the sqlite backup API so it is safe even if some
    process still has the legacy file open. Never overwrites an existing new DB,
    and never fires for a REDIRECTED path (tests point _DB_PATH at temp files —
    copying the real memory into them would break their isolation)."""
    if _DB_PATH != _DEFAULT_DB_PATH or _DB_PATH.exists() or not _LEGACY_DB_PATH.exists():
        return
    try:
        src = sqlite3.connect(str(_LEGACY_DB_PATH), timeout=30)
        try:
            dst = sqlite3.connect(str(_DB_PATH), timeout=30)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    except Exception:
        # A failed copy must not leave a half-DB masking the legacy data.
        try:
            _DB_PATH.unlink(missing_ok=True)
        except Exception:
            pass


def _db() -> sqlite3.Connection:
    db = _db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    # Only for the shared file. An account's database has already taken whatever
    # its own account already holds, and promoting the repo-local DB
    # here as well would hand the same pre-account graph to EVERY account that
    # signs in — which is how the first version of this leaked.
    if db == _DB_PATH:
        _migrate_legacy_db()
    # timeout + busy_timeout: the dashboard poller and the reflection daemon both
    # write here — waiting out a writer beats surfacing 'database is locked'.
    con = sqlite3.connect(str(db), timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS nodes (
            codebase  TEXT NOT NULL,
            kind      TEXT NOT NULL,           -- 'file'|'function'|'class'|'method'|'constant'
            path      TEXT NOT NULL,           -- repo-relative file path
            name      TEXT NOT NULL,           -- symbol name ('' for a file node)
            signature TEXT DEFAULT '',
            summary   TEXT DEFAULT '',
            lineno    INTEGER DEFAULT 0,
            logic     TEXT DEFAULT '',         -- json: the node's deterministic design logic
            PRIMARY KEY (codebase, kind, path, name)
        );
        CREATE TABLE IF NOT EXISTS whys (
            codebase  TEXT NOT NULL,
            commit_id TEXT NOT NULL,
            ts        REAL DEFAULT 0,
            author    TEXT DEFAULT '',
            subject   TEXT DEFAULT '',
            files     TEXT DEFAULT '[]',       -- json list
            intent    TEXT DEFAULT '',
            reasoning TEXT DEFAULT '',
            why       TEXT DEFAULT '',
            affects   TEXT DEFAULT '[]',       -- json list
            source    TEXT DEFAULT 'git',      -- 'git' (backfill) | 'nexus' (captured)
            seq       INTEGER DEFAULT 0,       -- Nexus's own update number (see _next_seq)
            PRIMARY KEY (codebase, commit_id)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS node_fts USING fts5(
            codebase, kind, path, name, body, tokenize='porter');
        -- (D) per-node embedding for SEMANTIC search ('find by meaning'), populated
        -- idle. vec is a json float list; cosine is done in Python (fine at this scale).
        -- `model` is which embedder produced vec — comparing cosine similarity across
        -- two different models is meaningless, so a role switch must not silently mix
        -- old and new vectors; embed_nodes treats a stamp mismatch as un-embedded.
        CREATE TABLE IF NOT EXISTS node_vec (
            codebase TEXT NOT NULL, path TEXT NOT NULL, name TEXT NOT NULL,
            dim INTEGER NOT NULL, vec TEXT NOT NULL, model TEXT DEFAULT '',
            PRIMARY KEY (codebase, path, name)
        );
        -- CONTENT-ADDRESSED PARSE CACHE. Re-indexing re-parsed every file every
        -- time, so keeping a graph current cost the same as building it from
        -- nothing — which is why re-indexing was rare, why the index was usually
        -- stale, and why _MAX_FILES has to exist at all. Parsing is the whole
        -- expense; edge resolution is dictionary work over data already in
        -- memory. Keyed on the file's CONTENT, so it is correct across clones,
        -- checkouts and restored backups, where mtime is not.
        CREATE TABLE IF NOT EXISTS file_extract (
            codebase TEXT NOT NULL,
            path     TEXT NOT NULL,
            hash     TEXT NOT NULL,
            extract  TEXT NOT NULL,       -- json: symbols, imports, from_imports, calls
            ops      TEXT NOT NULL,       -- json: env / expose / call (operational scan)
            summary  TEXT DEFAULT '',     -- the file node's one-line summary
            inferred_hash TEXT DEFAULT '', -- content hash last successfully LLM-inferred
            PRIMARY KEY (codebase, path)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS why_fts USING fts5(
            codebase, commit_id, body, tokenize='porter');
        CREATE TABLE IF NOT EXISTS codebases (
            codebase   TEXT PRIMARY KEY,
            display    TEXT DEFAULT '',
            root       TEXT DEFAULT '',
            indexed_at REAL DEFAULT 0,
            n_files    INTEGER DEFAULT 0,
            n_symbols  INTEGER DEFAULT 0,
            head       TEXT DEFAULT '',        -- last-ingested git HEAD (for sync)
            -- When an auto-refresh CLAIMED this codebase, 0 when none is running.
            -- In this table because the processes that need to agree (CLI, MCP
            -- server, API server, editor agents) share nothing else; see
            -- `request_refresh`.
            refreshing_at REAL DEFAULT 0,
            -- Resolver generation. Fast-path skip is only valid against this.
            structure_algo INTEGER DEFAULT 0,
            -- Fingerprint of the symbol index last fully covered by infer_relations.
            ontology_sig TEXT DEFAULT ''
        );
        -- The ontology: typed relationships between nodes. A node id is a file
        -- path ('core/x.py') or a symbol ('core/x.py#Foo' / 'core/x.py#Foo.bar').
        --   imports   file  → file   (internal deps only — the architecture graph)
        --   inherits  class → class  (OO structure)
        --   contains  file  → symbol, class → method (hierarchy)
        --   co_change file  ↔ file   (changed in the same commits — coupling git
        --             reveals that static analysis can't; weight = #commits)
        -- `type` is an OPEN vocabulary, not a fixed enum: AST gives the syntactic
        -- backbone (imports/calls/inherits/…) and the idle LLM pass mints semantic
        -- types dynamically (validates/configures/orchestrates/…). `source` keeps
        -- 'static' (deterministic, rebuilt on index) apart from 'inferred' (LLM,
        -- preserved across structure reindexes).
        CREATE TABLE IF NOT EXISTS edges (
            codebase    TEXT NOT NULL,
            src         TEXT NOT NULL,
            dst         TEXT NOT NULL,
            type        TEXT NOT NULL,
            weight      INTEGER DEFAULT 1,
            source      TEXT DEFAULT 'static',
            description TEXT DEFAULT '',          -- the relation's meaning/effect
            PRIMARY KEY (codebase, src, dst, type)
        );
        CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(codebase, src);
        CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(codebase, dst);
        """
    )
    try:
        ecols = {r[1] for r in con.execute("PRAGMA table_info(edges)")}
        if "source" not in ecols:
            con.execute("ALTER TABLE edges ADD COLUMN source TEXT DEFAULT 'static'")
        if "description" not in ecols:
            con.execute("ALTER TABLE edges ADD COLUMN description TEXT DEFAULT ''")
    except Exception:
        pass
    # Migrate older DBs that predate the `head` / `refreshing_at` columns.
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(codebases)")}
        if "head" not in cols:
            con.execute("ALTER TABLE codebases ADD COLUMN head TEXT DEFAULT ''")
        if "refreshing_at" not in cols:
            con.execute("ALTER TABLE codebases ADD COLUMN refreshing_at REAL DEFAULT 0")
        if "structure_algo" not in cols:
            con.execute("ALTER TABLE codebases ADD COLUMN structure_algo INTEGER DEFAULT 0")
        if "ontology_sig" not in cols:
            con.execute("ALTER TABLE codebases ADD COLUMN ontology_sig TEXT DEFAULT ''")
    except Exception:
        pass
    # The parse cache's file summary. A column added to a CREATE TABLE IF NOT
    # EXISTS never reaches a database that already has the table — and a cache
    # that raises on read is worse than no cache, because it takes indexing
    # down with it rather than merely being slow.
    try:
        fcols = {r[1] for r in con.execute("PRAGMA table_info(file_extract)")}
        if fcols and "summary" not in fcols:
            con.execute("ALTER TABLE file_extract ADD COLUMN summary TEXT DEFAULT ''")
        if fcols and "inferred_hash" not in fcols:
            con.execute("ALTER TABLE file_extract ADD COLUMN inferred_hash TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        vcols = {r[1] for r in con.execute("PRAGMA table_info(node_vec)")}
        if vcols and "model" not in vcols:
            con.execute("ALTER TABLE node_vec ADD COLUMN model TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        ncols = {r[1] for r in con.execute("PRAGMA table_info(nodes)")}
        if "logic" not in ncols:
            con.execute("ALTER TABLE nodes ADD COLUMN logic TEXT DEFAULT ''")
    except Exception:
        pass
    # Update numbers (`seq`): Nexus's own per-codebase serial for each ingested
    # commit. Older DBs predate the column — add it, then number the history that
    # already exists in chronological order so #1 is genuinely the oldest.
    try:
        wcols = {r[1] for r in con.execute("PRAGMA table_info(whys)")}
        if "seq" not in wcols:
            con.execute("ALTER TABLE whys ADD COLUMN seq INTEGER DEFAULT 0")
        if con.execute("SELECT 1 FROM whys WHERE seq IS NULL OR seq=0 LIMIT 1").fetchone():
            for (cb,) in con.execute(
                    "SELECT DISTINCT codebase FROM whys WHERE seq IS NULL OR seq=0").fetchall():
                start = con.execute(
                    "SELECT COALESCE(MAX(seq),0) FROM whys WHERE codebase=?", (cb,)).fetchone()[0]
                rows = con.execute(
                    "SELECT commit_id FROM whys WHERE codebase=? AND (seq IS NULL OR seq=0) "
                    "ORDER BY ts ASC, rowid ASC", (cb,)).fetchall()
                for i, (cid,) in enumerate(rows, start=start + 1):
                    con.execute("UPDATE whys SET seq=? WHERE codebase=? AND commit_id=?",
                                (i, cb, cid))
            con.commit()
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_whys_seq "
                    "ON whys(codebase, seq)")
    except Exception:
        pass
    return con


def _next_seq(con: sqlite3.Connection, key: str) -> int:
    """The next update number for a codebase.

    Numbers are assigned in INGESTION order and never reassigned. Chronological
    renumbering was rejected deliberately: an old commit arriving late (merge of
    a stale branch, rebase, force-push) would shift every number after it, and an
    identifier that changes meaning is worse than one that's occasionally out of
    date order. In normal operation commits arrive in order, so seq reads as the
    repo's timeline anyway."""
    row = con.execute("SELECT COALESCE(MAX(seq),0) FROM whys WHERE codebase=?",
                      (key,)).fetchone()
    return int(row[0] or 0) + 1


def parse_update_ref(ref: str) -> Optional[int]:
    """Recognise a Nexus update reference ('#42', 'update 42', '42') → 42.
    Returns None for anything else (a path, a SHA, a topic) so callers can fall
    through to their normal lookup."""
    s = str(ref or "").strip().lower()
    for prefix in ("#", "update ", "update#", "u"):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
            break
    return int(s) if s.isdigit() else None


def _git_resolve_ref(root: str | Path, ref: str) -> str:
    """Resolve ANY git ref — 'HEAD', a branch, a tag, 'HEAD~2', a short SHA —
    to its full commit SHA. '' if root isn't a git repo or ref doesn't
    resolve; never raises, so callers fall through to their own lookup."""
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", str(ref)],
                           capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _git_head(root: str | Path) -> str:
    return _git_resolve_ref(root, "HEAD")


# ── codebase identity ────────────────────────────────────────────────────────

def _codebase_key(root: str | Path) -> str:
    """A stable key for a codebase = its absolute root path."""
    return str(Path(root).resolve()).replace("\\", "/")


# The active workspace, PUSHED here by whoever owns it — `core.code_tools` when
# the agent layer is loaded, nothing at all when Codewiki runs standalone.
#
# This used to be `from core.code_tools import get_workspace`, and that single
# line was the entire dependency cycle between Codewiki and the agent's tool
# layer: the platform importing its own consumer to ask where it was. Inverting
# it is what lets Codewiki sit UNDERNEATH Nexus rather than beside it, and it
# follows the pattern core/identity.py already uses for the same class of
# problem — the authority pushes, the dependent never goes looking. A push is a
# fact; a search is a hope.
_active_root: Optional[Path] = None


def set_active_root(path: str | Path | None) -> None:
    """Claim the codebase being worked in. Idempotent, and None clears it."""
    global _active_root
    _active_root = Path(path) if path else None


def active_codebase() -> tuple[str, Path]:
    """(key, root) of the codebase currently being worked in — the workspace
    pushed by the host application, or the current directory when nothing has
    claimed one.

    Standalone Codewiki takes the second branch, which is the correct answer
    for it: there is no Engineer workspace in an install that has no Engineer,
    and the directory the user ran `codewiki` from is the repo they mean."""
    root = _active_root or Path(".").resolve()
    return _codebase_key(root), root


def _resolve_codebase(codebase: Optional[str],
                      strict: bool = False) -> tuple[str, Optional[Path]]:
    """Map a caller-supplied codebase (key, display name, or None) to (key, root).

    An unknown name answers with the active codebase, which suits a read typed
    from inside the repo. `strict` raises LookupError instead, for callers that
    WRITE what they resolve: a mistyped name must not publish another repo."""
    if not codebase:
        return active_codebase()
    want = str(codebase).strip()
    as_path = _codebase_key(want) if strict else ""
    con = _db()
    try:
        for key, display, root in con.execute(
                "SELECT codebase, display, root FROM codebases"):
            if want in (key, display) or as_path == key or want == Path(key).name:
                return key, (Path(root) if root else None)
    finally:
        con.close()
    active = active_codebase()
    if strict and as_path != active[0]:
        raise LookupError(f"no indexed codebase is named '{want}'")
    return active


# ── indexing (read-only) ─────────────────────────────────────────────────────

def _first_doc_line(node: ast.AST) -> str:
    try:
        doc = ast.get_docstring(node)  # type: ignore[arg-type]
    except Exception:
        doc = None
    if not doc:
        return ""
    return doc.strip().splitlines()[0].strip()[:200]


def _py_signature(node: ast.AST) -> str:
    try:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args]
            if node.args.vararg:
                args.append("*" + node.args.vararg.arg)
            if node.args.kwarg:
                args.append("**" + node.args.kwarg.arg)
            prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
            return f"{prefix}{node.name}({', '.join(args)})"
        if isinstance(node, ast.ClassDef):
            bases = [b.id for b in node.bases if isinstance(b, ast.Name)]
            return f"class {node.name}" + (f"({', '.join(bases)})" if bases else "")
    except Exception:
        pass
    return ""


def _call_name(node: ast.Call) -> Optional[str]:
    """The short callee name of a call: foo() → 'foo', obj.bar() → 'bar'."""
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _scope_nodes(fnode: ast.AST):
    """Walk one executable scope without attributing nested bodies to it."""
    def visit(node):
        if node is not fnode and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                   ast.ClassDef, ast.Lambda)):
            return
        yield node
        for child in ast.iter_child_nodes(node):
            yield from visit(child)
    yield from visit(fnode)


def _calls_in(fnode: ast.AST) -> list[str]:
    calls = []
    for node in _scope_nodes(fnode):
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func) if isinstance(node.func, ast.Attribute) else _call_name(node)
            if name:
                calls.append(name)
    return calls


# ── deterministic node logic (the contract a node carries, no LLM) ───────────

def _unparse(node) -> Optional[str]:
    try:
        return ast.unparse(node)
    except Exception:
        return None


def _attr_root(node: ast.AST) -> tuple[Optional[str], Optional[str]]:
    """For an Attribute chain (os.path.join), return (leftmost name, immediate attr)."""
    attr = node.attr if isinstance(node, ast.Attribute) else None
    cur = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return (cur.id if isinstance(cur, ast.Name) else None), attr


def _call_effect(call: ast.Call) -> Optional[str]:
    """Classify a call into a provable side-effect category, or None (no signal).
    Conservative on purpose — a false 'pure' is worse than an unknown."""
    f = call.func
    if isinstance(f, ast.Name):
        if f.id in ("open",):
            return "file"
        if f.id in ("print", "input"):
            return "console"
        return None
    if isinstance(f, ast.Attribute):
        root, attr = _attr_root(f)
        if root in ("requests", "httpx", "urllib", "urllib2", "urllib3", "aiohttp", "socket", "http"):
            return "network"
        if root == "subprocess":
            return "process"
        if root == "os":
            if attr in ("system", "popen", "execv", "execve", "spawnv", "startfile"):
                return "process"
            if attr in ("remove", "unlink", "rename", "replace", "mkdir", "makedirs", "rmdir"):
                return "file"
            if attr in ("getenv", "putenv", "environ", "setenv"):
                return "env"
        if root == "shutil":
            return "file"
        if root in ("random", "secrets"):
            return "random"
        if root in ("logging", "logger", "log", "_log"):
            return "log"
        if attr in ("write_text", "write_bytes", "read_text", "read_bytes", "mkdir",
                    "unlink", "touch", "rmdir", "write", "writelines"):
            return "file"
        if attr in ("execute", "executemany", "executescript", "cursor", "commit",
                    "fetchall", "fetchone"):
            return "db"
    return None


def _exc_name(raise_node: ast.Raise) -> Optional[str]:
    e = raise_node.exc
    if e is None:
        return None
    if isinstance(e, ast.Call):
        e = e.func
    if isinstance(e, ast.Name):
        return e.id
    if isinstance(e, ast.Attribute):
        return e.attr
    return None


def _dec_name(d: ast.AST) -> Optional[str]:
    if isinstance(d, ast.Call):
        d = d.func
    if isinstance(d, ast.Name):
        return d.id
    if isinstance(d, ast.Attribute):
        return d.attr
    return None


def _func_role(name: str, decs: list[str], effects: list[str], pure: bool,
               mutates_state: bool = False) -> str:
    ds = set(decs)
    if ds & {"property", "cached_property"}:
        return "accessor"
    if ds & {"route", "get", "post", "put", "delete", "patch", "websocket", "endpoint"}:
        return "endpoint"
    if name.startswith("test_"):
        return "test"
    if name == "__init__":
        return "constructor"
    if name in ("__enter__", "__exit__", "__aenter__", "__aexit__"):
        return "context-manager"
    if any(e in effects for e in ("network", "db", "file", "process")):
        return "io"
    if pure:
        return "pure"
    if mutates_state:
        return "mutator"
    if name.startswith("_"):
        return "internal"
    return "logic"


def _func_logic(fn, kind: str) -> dict:
    """The deterministic, provable logic of a function/method — its contract and
    behaviour, read straight from the AST. No model, no guessing."""
    raises: set[str] = set()
    effects: set[str] = set()
    n_calls = 0
    complexity = 1
    mutates_global = mutates_state = False
    for n in _scope_nodes(fn):
        if isinstance(n, ast.Raise):
            nm = _exc_name(n)
            if nm:
                raises.add(nm)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            mutates_global = True
        elif isinstance(n, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try,
                            ast.With, ast.AsyncWith, ast.IfExp, ast.BoolOp, ast.comprehension)):
            complexity += 1
        elif isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
            if any(isinstance(t, (ast.Subscript, ast.Attribute)) for t in tgts):
                mutates_state = True   # writes through an object/container (e.g. self[k]=v)
        elif isinstance(n, ast.Delete):
            if any(isinstance(t, (ast.Subscript, ast.Attribute)) for t in n.targets):
                mutates_state = True
        elif isinstance(n, ast.Call):
            n_calls += 1
            c = _call_effect(n)
            if c:
                effects.add(c)
    is_async = isinstance(fn, ast.AsyncFunctionDef)
    decs = [d for d in (_dec_name(x) for x in fn.decorator_list) if d]
    a = fn.args
    params: list[str] = []
    for arg in list(getattr(a, "posonlyargs", [])) + list(a.args) + list(a.kwonlyargs):
        t = _unparse(arg.annotation) if arg.annotation is not None else None
        params.append(arg.arg + (f": {t}" if t else ""))
    if a.vararg:
        params.append("*" + a.vararg.arg)
    if a.kwarg:
        params.append("**" + a.kwarg.arg)
    eff = sorted(effects)
    pure = (not eff) and (not mutates_global) and (not mutates_state) and (not is_async)
    return {"role": _func_role(fn.name.split(".")[-1], decs, eff, pure, mutates_state),
            "params": params, "returns": _unparse(fn.returns) if fn.returns is not None else None,
            "decorators": decs, "async": is_async, "raises": sorted(raises),
            "effects": eff, "pure": pure, "mutates_global": mutates_global,
            "mutates_state": mutates_state, "calls": n_calls, "complexity": complexity}


# Language-agnostic effect evidence: high-precision text patterns that prove a
# side-effect category in ANY language (the tree-sitter extractors' analog of
# Python's _call_effect). Conservative on purpose — only claim what the text shows.
_TEXT_EFFECT_PATS = [
    ("network", re.compile(r"\b(fetch\s*\(|axios[.(]|XMLHttpRequest|WebSocket|websocket|"
                           r"http\.(request|get|post)|requests\.\w|urllib|httpx|net/http|"
                           r"reqwest|HttpClient)")),
    ("file",    re.compile(r"\b(fs\.\w+|readFile|writeFile|createReadStream|createWriteStream|"
                           r"open\s*\(|os\.(Open|Create|Remove|ReadFile|WriteFile)|"
                           r"File\.(read|write|open)|fopen|ioutil\.)")),
    ("db",      re.compile(r"(\bquery\s*\(|\bexecute\s*\(|\bSELECT\s+|\bINSERT\s+INTO\b|"
                           r"\bUPDATE\s+\w+\s+SET\b|\bprisma\.|\bknex\b|\bcursor\s*\(|\.commit\s*\()",
                           re.I)),
    ("process", re.compile(r"\b(subprocess|child_process|spawn(Sync)?\s*\(|execSync|exec\s*\(|"
                           r"Command::new|ProcessBuilder)")),
    ("console", re.compile(r"\b(console\.(log|error|warn|info)|println!?\s*[(!]|"
                           r"fmt\.Print|System\.(out|err)\.|puts\s)")),
    ("env",     re.compile(r"\b(process\.env|os\.environ|getenv|std::env|ENV\[)")),
    ("log",     re.compile(r"\b(logger\.|logging\.|log\.(debug|info|warn|error)|slog\.|tracing::)")),
]
_TEXT_BRANCH_RE = re.compile(r"\b(if|for|while|case|when|catch|match|elif|else if)\b")


def _sig_params(sig: str) -> list[str]:
    """Parameter names from a signature's first (...) group — text-only, so it
    works for any language. Best-effort: strips types/defaults, keeps the name."""
    m = re.search(r"\(([^()]*)\)", sig or "")
    if not m or not m.group(1).strip():
        return []
    out = []
    for part in m.group(1).split(",")[:12]:
        part = part.split("=")[0].split(":")[0].strip()      # drop defaults + py/ts/rust types
        nm = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", part)
        if nm:
            # 'x' → x; 'int x' / 'final String name' (Java/C) → last identifier.
            out.append(nm[-1])
    return out


def _text_logic(name: str, sig: str, body: str) -> dict:
    """The language-agnostic node contract — what a symbol provably DOES, read
    from its raw text. Gives non-Python symbols the same fundamental 'logic'
    Python gets from its AST. Never claims purity (text can't rule out hidden
    state writes) — absence of evidence stays 'unknown', not 'pure'."""
    effects = sorted({eff for eff, pat in _TEXT_EFFECT_PATS if pat.search(body or "")})
    is_async = bool(re.search(r"\basync\b", sig or "")) or ".await" in (body or "")
    complexity = 1 + len(_TEXT_BRANCH_RE.findall(body or ""))
    return {"role": _func_role(name.split(".")[-1], [], effects, False),
            "params": _sig_params(sig), "async": is_async,
            "effects": effects, "complexity": complexity}


def _class_logic(cls: ast.ClassDef) -> dict:
    bases = []
    for b in cls.bases:
        if isinstance(b, ast.Name):
            bases.append(b.id)
        elif isinstance(b, ast.Attribute):
            bases.append(b.attr)
    decs = [d for d in (_dec_name(x) for x in cls.decorator_list) if d]
    methods = [n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    abstract = ("ABC" in bases or "ABCMeta" in bases or any(
        any(_dec_name(d) == "abstractmethod" for d in n.decorator_list)
        for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))))
    role = ("dataclass" if "dataclass" in decs
            else "enum" if any(b.endswith("Enum") for b in bases)
            else "exception" if any(b.endswith(("Error", "Exception")) for b in bases)
            else "abstract" if abstract else "class")
    # The class's STATE SHAPE — what an instance fundamentally holds: dataclass /
    # annotated fields + class attributes + every `self.x = ...` in any method.
    state: set[str] = set()
    for n in cls.body:
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            state.add(n.target.id)
        elif isinstance(n, ast.Assign):
            state.update(t.id for t in n.targets if isinstance(t, ast.Name))
    for n in ast.walk(cls):
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
            for t in tgts:
                if (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                        and t.value.id == "self"):
                    state.add(t.attr)
    return {"role": role, "bases": bases, "decorators": decs,
            "methods": methods, "n_methods": len(methods), "abstract": abstract,
            "state": sorted(state)[:24]}


def _is_constant_name(name: str) -> bool:
    """UPPER_SNAKE only. Lowercase module assignments are state and wiring --
    indexing those would bury the real surface, which is the mistake
    `_module_level` already warns about for function bodies."""
    return (len(name) > 1 and name.isupper() and not name.startswith("__")
            and name.lstrip("_")[:1].isalpha())


def _module_level(body):
    """Module-scope statements, INCLUDING those under control flow.

    `for node in tree.body` sees only what is written flush against the left
    margin, so anything defined inside `if` / `try` / `with` at module level was
    invisible to the graph. That is not an exotic shape — it is how a library
    writes a version shim, an optional-dependency fallback or a platform
    branch:

        if PY3:                        try:
            def iteritems(d): ...          import ujson as json
        else:                          except ImportError:
            def iteritems(d): ...          import json

    Found end to end rather than by reading: indexing six.py produced 125
    symbols and none of them were `iteritems`, which is one of the first things
    anyone would search that library for. A graph that silently omits a
    project's public API answers "no match" with exactly the confidence it uses
    for a real answer.

    These ARE module-level definitions — they bind module attributes at import
    time, and a caller reaches them as `six.iteritems`. Function BODIES are not
    descended into: a helper closed over inside another function is a different
    thing, and hoisting those would bury the real surface in noise.

    DEDUPED BY NAME, first wins. A shim defines the same name once per branch,
    and reporting `iteritems` twice would make the graph look like the library
    has two of them.
    """
    seen, out = set(), []

    def walk(stmts):
        for n in stmts:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if n.name in seen:
                    continue
                seen.add(n.name)
                out.append(n)
            elif isinstance(n, (ast.Assign, ast.AnnAssign)):
                # CONSTANTS bind module attributes exactly as a def does, and a
                # caller reaches them the same way. Omitting them made the most
                # common rename target -- a prefix, a server name, a limit --
                # unfindable, so every audit of one started with grep.
                names = [t.id for t in (n.targets if isinstance(n, ast.Assign)
                                        else [n.target])
                         if isinstance(t, ast.Name) and _is_constant_name(t.id)]
                if any(x not in seen for x in names):
                    seen.update(names)
                    out.append(n)
            elif isinstance(n, (ast.If, ast.Try, ast.With, ast.AsyncWith,
                                ast.For, ast.AsyncFor, ast.While)):
                for attr in ("body", "orelse", "finalbody", "handlers"):
                    part = getattr(n, attr, None) or []
                    if attr == "handlers":
                        for h in part:
                            walk(h.body)
                    else:
                        walk(part)
    walk(body)
    return out


def _extract_python(path: Path, root: Optional[Path] = None) -> dict:
    """Rich extraction for the ontology. `root` lets RELATIVE imports
    ('from .x import y', 'from ..pkg import z') resolve to absolute dotted
    modules — without it (or outside the root) they are skipped, never guessed.
    Returns:
      symbols      — functions/classes/methods (class entries carry 'bases')
      imports      — dotted module names (file→file import edges)
      from_imports — (local_name, module, orig_name) for symbol-level links + call
                     resolution ('from x import foo' makes 'foo' resolvable)
      calls        — (caller, callee_short) where caller is '' (module level),
                     a function name, or 'Class.method'; the call graph's raw edges
    """
    res = {"symbols": [], "imports": [], "from_imports": [], "calls": []}
    try:
        # utf-8-sig, not utf-8: a leading BOM survives plain utf-8 decoding as a
        # literal U+FEFF character, which ast.parse rejects as a SyntaxError —
        # silently caught below, so a BOM-saved file (common from some Windows
        # editors) lost 100% of its symbols with no signal anywhere. Found via
        # cli/interface.py: 10 top-level defs, zero symbols in the graph.
        tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        return res
    out, imports, from_imports, calls = res["symbols"], res["imports"], res["from_imports"], res["calls"]
    # The file's package path (dirs from root to the file) — the anchor that turns
    # a relative import into an absolute dotted module. None ⇒ can't resolve.
    rel_pkg: Optional[list[str]] = None
    if root is not None:
        try:
            rel_pkg = list(path.resolve().relative_to(Path(root).resolve()).parts[:-1])
        except Exception:
            rel_pkg = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(a.name for a in node.names if a.name)
            for a in node.names:
                from_imports.append((a.asname or a.name.split(".")[0],
                                     a.name if a.asname else a.name.split(".")[0], ""))
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            # 'from core import novgraph' → both 'core' and 'core.novgraph' so the
            # resolver can match whichever is the real internal file.
            imports.append(node.module)
            for a in node.names:
                if a.name:
                    imports.append(f"{node.module}.{a.name}")
                    from_imports.append((a.asname or a.name, node.module, a.name))
        elif isinstance(node, ast.ImportFrom) and node.level:
            # Relative import: level=1 is the file's own package, each extra level
            # one directory up. 'from .db import connect' in pkg/auth.py →
            # module 'pkg.db'; 'from . import db' → alias-as-module 'pkg.db'.
            if rel_pkg is None or node.level - 1 > len(rel_pkg):
                continue                       # can't anchor / escapes the repo root
            base = rel_pkg[:len(rel_pkg) - (node.level - 1)]
            mod = ".".join(base + (node.module.split(".") if node.module else []))
            if mod:
                imports.append(mod)
            for a in node.names:
                if not a.name:
                    continue
                imports.append(f"{mod}.{a.name}" if mod else a.name)
                from_imports.append((a.asname or a.name, mod or a.name, a.name))
    def extract_scope(body, prefix="", in_class=False):
        for node in _module_level(body):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                # The NAME and the line, never the value: a constant's value is
                # source text, and the projection has nowhere to put source.
                for t in (node.targets if isinstance(node, ast.Assign)
                          else [node.target]):
                    if isinstance(t, ast.Name) and _is_constant_name(t.id):
                        out.append({"kind": "constant", "lineno": node.lineno,
                                    "name": f"{prefix}.{t.id}" if prefix else t.id,
                                    "summary": ""})
                continue
            full = f"{prefix}.{node.name}" if prefix else node.name
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if in_class else "function"
                out.append({"kind": kind, "name": full,
                            "signature": _py_signature(node), "lineno": node.lineno,
                            "summary": _first_doc_line(node), "logic": _func_logic(node, kind)})
                calls.extend((full, c) for c in _calls_in(node))
                extract_scope(node.body, full)
            elif isinstance(node, ast.ClassDef):
                bases = [b.id for b in node.bases if isinstance(b, ast.Name)]
                out.append({"kind": "class", "name": full, "bases": bases,
                            "signature": _py_signature(node), "lineno": node.lineno,
                            "summary": _first_doc_line(node), "logic": _class_logic(node)})
                extract_scope(node.body, full, True)
    extract_scope(tree.body)
    return res


# ── JS / TS / JSX / TSX extraction (tree-sitter) ─────────────────────────────
# Produces the SAME {symbols, imports, from_imports, calls} contract as
# _extract_python, so storage, edges, the graph, consensus and the UI treat JS/TS
# identically — proving the extractor registry: a new language is a new function
# here, never a core change. tree-sitter + grammars load lazily and are cached; if
# they're not installed the extractor returns empty and the file falls through to
# the LLM extractor — degraded, never an error.
_TS_LANG_BY_SUFFIX = {".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
                      ".cjs": "javascript", ".ts": "typescript", ".tsx": "tsx"}
# Grammar registry: language name → (module, factory-attribute). Adding a language
# is ONE line here (+ a suffix mapping + a _TS_SPEC entry for the generic extractor)
# — never a change to the parser-loading or traversal code.
_TS_GRAMMARS = {
    "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx":        ("tree_sitter_typescript", "language_tsx"),
    "go":         ("tree_sitter_go", "language"),
    "rust":       ("tree_sitter_rust", "language"),
    "java":       ("tree_sitter_java", "language"),
    "c":          ("tree_sitter_c", "language"),
    "cpp":        ("tree_sitter_cpp", "language"),
    "ruby":       ("tree_sitter_ruby", "language"),
    # Declared but not installed here. The node kinds in _TS_SPEC below are
    # written and ready; each becomes real with one `pip install`, and until
    # then `missing_grammars()` names it rather than letting the language look
    # structureless.
    #
    # `tree_sitter_language_pack` was tried as a way to get all of these at once
    # and does NOT work: it vendors its own `builtins` tree-sitter core whose
    # Language and Parser types are incompatible with this one, and parsing
    # through it fails outright. Wiring it in would have meant a second
    # traversal path with different offset semantics — a subtly wrong answer
    # rather than an honestly absent one.
    "c_sharp":    ("tree_sitter_c_sharp", "language"),
    "php":        ("tree_sitter_php", "language_php"),
    "kotlin":     ("tree_sitter_kotlin", "language"),
    "swift":      ("tree_sitter_swift", "language"),
    "scala":      ("tree_sitter_scala", "language"),
    "lua":        ("tree_sitter_lua", "language"),
    "bash":       ("tree_sitter_bash", "language"),
}
_TS_MISSING: set = set()           # languages asked for with no grammar available
_TS_PARSERS: dict[str, Any] = {}   # lang → Parser or None (failures cached too)
_TS_CORE_MISSING = False           # only set if the `tree_sitter` core itself is absent


def _ts_parser(lang_name: str):
    """Lazily build + cache a tree-sitter parser, or None if tree-sitter / the
    grammar isn't installed. Caches per-language (including failures) so a single
    missing grammar never disables the others, and we don't retry imports per file."""
    global _TS_CORE_MISSING
    if _TS_CORE_MISSING:
        return None
    if lang_name in _TS_PARSERS:
        return _TS_PARSERS[lang_name]
    spec = _TS_GRAMMARS.get(lang_name)
    if not spec:
        _TS_PARSERS[lang_name] = None
        return None
    try:
        import tree_sitter as _ts
    except Exception:
        _TS_CORE_MISSING = True
        return None
    modname, factory = spec
    try:
        mod = __import__(modname)
        p = _ts.Parser(_ts.Language(getattr(mod, factory)()))
    except Exception:
        # NOT SILENT ANY MORE. A missing grammar used to be indistinguishable
        # from a language with no structure: the file got a node, zero symbols,
        # and nothing anywhere said why. Recording it is what lets coverage
        # report "php: 12 files — grammar not installed" instead of leaving a
        # reader to conclude their PHP has no functions in it.
        p = None
        _TS_MISSING.add(lang_name)
    _TS_PARSERS[lang_name] = p
    return p


def missing_grammars() -> set:
    """Languages this build was ASKED to parse and had no grammar for.

    Populated lazily, so it only ever names languages a codebase actually
    contains — a repo with no Kotlin never reports Kotlin missing.
    """
    return set(_TS_MISSING)


def _resolve_js_import(spec: str, path: Path, root: Optional[Path]) -> Optional[str]:
    """Resolve a JS/TS RELATIVE import ('./x', '../a/b') to a repo-relative file that
    exists on disk, or None for bare/external packages (react, lodash). Mirrors
    Node/TS resolution: literal file → common extensions → /index.*."""
    if root is None or not spec.startswith("."):
        return None
    base = path.parent / spec
    tries = [base] if base.suffix else []
    tries += [Path(str(base) + e) for e in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")]
    tries += [base / ("index" + e) for e in (".ts", ".tsx", ".js", ".jsx")]
    try:
        rootr = Path(root).resolve()
    except Exception:
        return None
    for t in tries:
        try:
            tr = t.resolve()
            if tr.is_file():
                return str(tr.relative_to(rootr)).replace("\\", "/")
        except Exception:
            continue
    return None


def _extract_js_ts(path: Path, root: Optional[Path] = None) -> dict:
    """tree-sitter extraction for JS/JSX/TS/TSX → _extract_python's exact shape."""
    res = {"symbols": [], "imports": [], "from_imports": [], "calls": []}
    lang = _TS_LANG_BY_SUFFIX.get(path.suffix.lower())
    if not lang:
        return res
    parser = _ts_parser(lang)
    if parser is None:
        return res
    try:
        src = path.read_bytes()
        tree = parser.parse(src)
    except Exception:
        return res

    def txt(n) -> str:
        try:
            return src[n.start_byte:n.end_byte].decode("utf-8", "replace")
        except Exception:
            return ""

    def field(n, name):
        try:
            return n.child_by_field_name(name)
        except Exception:
            return None

    def name_of(n) -> str:
        nm = field(n, "name")
        return txt(nm) if nm is not None else ""

    def sig_of(n) -> str:
        body = field(n, "body")
        end = body.start_byte if body is not None else n.end_byte
        try:
            return _norm_ws(src[n.start_byte:end].decode("utf-8", "replace"))[:200]
        except Exception:
            return ""

    def summary_of(n) -> str:
        prev = n.prev_sibling
        if prev is not None and prev.type == "comment":
            c = txt(prev)
            if c.startswith("/**"):
                for line in c.splitlines():
                    s = line.strip().lstrip("/*").strip().rstrip("*/").strip()
                    if s and not s.startswith("@"):
                        return s[:200]
        return ""

    def calls_in(n) -> list:
        out, stack = [], [n]
        while stack:
            c = stack.pop()
            for ch in c.named_children:
                if ch.type == "call_expression":
                    f = field(ch, "function")
                    if f is not None:
                        if f.type == "identifier":
                            out.append(txt(f))
                        elif f.type == "member_expression":
                            prop = field(f, "property")
                            if prop is not None:
                                out.append(txt(prop))
                stack.append(ch)
        return out

    def class_bases(n) -> list:
        bases = []
        for ch in n.named_children:
            if ch.type == "class_heritage":
                for sub in ch.named_children:
                    if sub.type in ("identifier", "type_identifier"):
                        bases.append(txt(sub))
                    else:
                        for d in sub.named_children:
                            if d.type in ("identifier", "type_identifier"):
                                bases.append(txt(d))
        return bases

    syms, calls = res["symbols"], res["calls"]

    def add_function(n, jsdoc_from=None):
        nm = name_of(n)
        if nm:
            syms.append({"kind": "function", "name": nm, "signature": sig_of(n),
                         "lineno": n.start_point[0] + 1, "summary": summary_of(jsdoc_from or n),
                         "logic": _text_logic(nm, sig_of(n), txt(n))})
            calls.extend((nm, c) for c in calls_in(n))

    def add_class(n, jsdoc_from=None):
        nm = name_of(n)
        if not nm:
            return
        cls_entry = {"kind": "class", "name": nm, "bases": class_bases(n),
                     "signature": sig_of(n), "lineno": n.start_point[0] + 1,
                     "summary": summary_of(jsdoc_from or n)}
        syms.append(cls_entry)
        body = field(n, "body")
        methods: list[str] = []
        if body is not None:
            for m in body.named_children:
                if m.type in ("method_definition", "method_signature"):
                    mn = name_of(m)
                    if mn:
                        full = f"{nm}.{mn}"
                        methods.append(mn)
                        syms.append({"kind": "method", "name": full, "signature": sig_of(m),
                                     "lineno": m.start_point[0] + 1, "summary": summary_of(m),
                                     "logic": _text_logic(full, sig_of(m), txt(m))})
                        calls.extend((full, c) for c in calls_in(m))
        cls_entry["logic"] = {"role": "class", "bases": cls_entry["bases"],
                              "methods": methods, "n_methods": len(methods)}

    def handle_decl(n, jsdoc_from=None):
        t = n.type
        if t in ("function_declaration", "generator_function_declaration"):
            add_function(n, jsdoc_from)
        elif t in ("class_declaration", "abstract_class_declaration", "interface_declaration"):
            add_class(n, jsdoc_from)
        elif t in ("lexical_declaration", "variable_declaration"):
            for d in n.named_children:
                if d.type == "variable_declarator":
                    val = field(d, "value")
                    if val is not None and val.type in ("arrow_function", "function", "function_expression"):
                        nm = name_of(d)
                        if nm:
                            syms.append({"kind": "function", "name": nm, "signature": sig_of(d),
                                         "lineno": d.start_point[0] + 1, "summary": summary_of(jsdoc_from or n),
                                         "logic": _text_logic(nm, sig_of(d), txt(val))})
                            calls.extend((nm, c) for c in calls_in(val))

    # Top-level declarations (unwrap `export` / `export default`; keep the export
    # node so a JSDoc comment above the export still attaches).
    for node in tree.root_node.named_children:
        if node.type == "export_statement":
            decl = field(node, "declaration") or (node.named_children[0] if node.named_children else None)
            if decl is not None:
                handle_decl(decl, jsdoc_from=node)
        else:
            handle_decl(node)

    # Imports (+ re-exports) — scan the whole tree so nested/require-style ones count.
    stack = [tree.root_node]
    while stack:
        c = stack.pop()
        for ch in c.named_children:
            if ch.type == "export_statement":
                # Re-export: `export { x } from './mod'` — a real file dependency.
                srcn = field(ch, "source")
                spec = txt(srcn).strip().strip("'\"`") if srcn is not None else ""
                resolved = _resolve_js_import(spec, path, root)
                if resolved:
                    res["imports"].append(resolved)
            elif ch.type == "call_expression":
                # CommonJS: `require('./mod')` — the whole dependency story for
                # plain-Node codebases, invisible to the import_statement scan.
                f = field(ch, "function")
                if f is not None and f.type == "identifier" and txt(f) == "require":
                    args = field(ch, "arguments")
                    a0 = args.named_children[0] if (args is not None and args.named_children) else None
                    if a0 is not None and a0.type == "string":
                        resolved = _resolve_js_import(txt(a0).strip().strip("'\"`"), path, root)
                        if resolved:
                            res["imports"].append(resolved)
            elif ch.type == "import_statement":
                srcn = field(ch, "source")
                spec = txt(srcn).strip().strip("'\"`") if srcn is not None else ""
                resolved = _resolve_js_import(spec, path, root)
                if resolved:
                    res["imports"].append(resolved)
                    for sub in ch.named_children:
                        if sub.type == "import_clause":
                            for nn in sub.named_children:
                                if nn.type == "named_imports":
                                    for spec_i in nn.named_children:
                                        if spec_i.type == "import_specifier":
                                            nm_node = field(spec_i, "name")
                                            alias = field(spec_i, "alias")
                                            orig = txt(nm_node) if nm_node is not None else ""
                                            local = txt(alias) if alias is not None else orig
                                            if orig:
                                                res["from_imports"].append((local, resolved, orig))
            stack.append(ch)
    return res


# ── Generic tree-sitter extraction (Go, Rust, Java, C, … ) ───────────────────
# ONE extractor for every language that doesn't warrant a bespoke one. It is
# driven entirely by data: _TS_GENERIC_BY_SUFFIX (which grammar) + _TS_SPEC (which
# node kinds are functions/classes/methods/calls/imports). Adding a language is a
# table entry + a grammar line in _TS_GRAMMARS — NEVER new traversal code. This is
# the universal structural floor: before this, anything but Python/JS/TS produced
# zero symbols and zero AST edges (measured across Go/Rust/Java/C repos).
_TS_GENERIC_BY_SUFFIX = {
    ".go": "go", ".rs": "rust", ".java": "java", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".rb": "ruby",
    ".cs": "c_sharp", ".php": "php", ".kt": "kotlin", ".kts": "kotlin",
    ".swift": "swift", ".scala": "scala", ".lua": "lua", ".sh": "bash",
}
# Per-language node-kind roles (standard tree-sitter grammar node names):
#   func      → free function          method → bound method (own node type)
#   class     → type/struct/class/enum  container → holds methods as `func` nodes
#                                                   (e.g. Rust `impl`)
#   call/import → call sites / import statements
_TS_SPEC = {
    "go": {
        "func": {"function_declaration"}, "method": {"method_declaration"},
        "class": {"type_spec"}, "call": {"call_expression"},
        "import": {"import_spec"},
    },
    "rust": {
        "func": {"function_item"},
        "class": {"struct_item", "enum_item", "trait_item", "union_item"},
        "container": {"impl_item"},
        "call": {"call_expression", "macro_invocation"},
        "import": {"use_declaration"},
    },
    "java": {
        "class": {"class_declaration", "interface_declaration",
                  "enum_declaration", "record_declaration"},
        "method": {"method_declaration", "constructor_declaration"},
        "call": {"method_invocation"}, "import": {"import_declaration"},
    },
    "c": {
        "func": {"function_definition"},
        "class": {"struct_specifier", "union_specifier", "enum_specifier"},
        "call": {"call_expression"}, "import": {"preproc_include"},
    },
    "cpp": {
        "func": {"function_definition"},
        # class/struct double as containers: a function_definition nested in one is
        # a method of it (C++ structs can have methods, unlike C).
        "class": {"class_specifier", "struct_specifier", "union_specifier", "enum_specifier"},
        "container": {"class_specifier", "struct_specifier"},
        "call": {"call_expression"}, "import": {"preproc_include"},
    },
    "ruby": {
        # Ruby `def` is a `method` node everywhere; the generic walker labels it a
        # function when it has no enclosing class/module (see the methk branch).
        "method": {"method", "singleton_method"},
        "class": {"class", "module"},
        "call": {"call"},   # `require` is a call, so imports are left to the LLM floor
    },
    "c_sharp": {
        "class": {"class_declaration", "interface_declaration", "struct_declaration",
                  "record_declaration", "enum_declaration"},
        "method": {"method_declaration", "constructor_declaration",
                   "property_declaration"},
        "func": {"local_function_statement"},
        "call": {"invocation_expression"}, "import": {"using_directive"},
    },
    "php": {
        "func": {"function_definition"},
        "method": {"method_declaration"},
        "class": {"class_declaration", "interface_declaration", "trait_declaration",
                  "enum_declaration"},
        "call": {"function_call_expression", "member_call_expression"},
        "import": {"namespace_use_declaration"},
    },
    "kotlin": {
        "func": {"function_declaration"},
        "class": {"class_declaration", "object_declaration"},
        "call": {"call_expression"}, "import": {"import_header"},
    },
    "swift": {
        "func": {"function_declaration"},
        "class": {"class_declaration", "protocol_declaration"},
        "call": {"call_expression"}, "import": {"import_declaration"},
    },
    "scala": {
        "func": {"function_definition"},
        "class": {"class_definition", "object_definition", "trait_definition"},
        "call": {"call_expression"}, "import": {"import_declaration"},
    },
    "lua": {
        "func": {"function_declaration"},
        "call": {"function_call"},
    },
    "bash": {
        # A shell script's structure IS its functions. Installers and CI glue are
        # real code that decides how a product reaches a user, and they were
        # producing nothing at all.
        "func": {"function_definition"},
        "call": {"command"},
    },
}


def _extract_ts_generic(path: Path, root: Optional[Path] = None) -> dict:
    """Deterministic structure for any _TS_SPEC language → _extract_python's exact
    {symbols, imports, from_imports, calls} contract. Language differences live in
    the data tables, not here, so this code is the same for Go, Rust, Java and C."""
    res = {"symbols": [], "imports": [], "from_imports": [], "calls": []}
    lang = _TS_GENERIC_BY_SUFFIX.get(path.suffix.lower())
    if not lang:
        return res
    parser = _ts_parser(lang)
    if parser is None:
        return res
    spec = _TS_SPEC.get(lang, {})
    try:
        src = path.read_bytes()
        tree = parser.parse(src)
    except Exception:
        return res

    funck = spec.get("func", set());     methk = spec.get("method", set())
    classk = spec.get("class", set());   contk = spec.get("container", set())
    callk = spec.get("call", set());     importk = spec.get("import", set())

    def txt(n) -> str:
        try:
            return src[n.start_byte:n.end_byte].decode("utf-8", "replace")
        except Exception:
            return ""

    def field(n, name):
        try:
            return n.child_by_field_name(name)
        except Exception:
            return None

    _NAME_KINDS = ("identifier", "type_identifier", "field_identifier", "name")

    def first_ident(n, kinds=_NAME_KINDS, maxdepth=4) -> str:
        """Shallow breadth-first search for the first name-like token — for
        grammars where the name isn't a direct `name` field (e.g. a C function's
        name is buried in its declarator)."""
        queue = [(n, 0)]
        while queue:
            cur, d = queue.pop(0)
            if d > maxdepth:
                continue
            for ch in cur.named_children:
                if ch.type in kinds:
                    return txt(ch)
                queue.append((ch, d + 1))
        return ""

    def name_of(n) -> str:
        nm = field(n, "name")
        return txt(nm) if nm is not None else first_ident(n)

    def sig_of(n) -> str:
        body = field(n, "body") or field(n, "block")
        end = body.start_byte if body is not None else n.end_byte
        try:
            return _norm_ws(src[n.start_byte:end].decode("utf-8", "replace"))[:200]
        except Exception:
            return ""

    def summary_of(n) -> str:
        prev = n.prev_sibling
        if prev is not None and prev.type in ("comment", "line_comment", "block_comment"):
            c = txt(prev).lstrip("/*#! ").strip()
            return c.splitlines()[0][:200] if c else ""
        return ""

    def callees(n) -> list:
        out, stack = [], [n]
        while stack:
            cur = stack.pop()
            for ch in cur.named_children:
                if ch.type in callk:
                    tgt = field(ch, "function") or field(ch, "name") or field(ch, "method")
                    if tgt is None and ch.named_children:
                        tgt = ch.named_children[0]
                    if tgt is not None:
                        nm = (first_ident(tgt, ("identifier", "field_identifier", "type_identifier"), 3)
                              or txt(tgt))
                        nm = nm.split(".")[-1].split("::")[-1].strip()
                        if nm.isidentifier():
                            out.append(nm)
                stack.append(ch)
        return out

    def container_owner(n) -> str:
        """Nearest enclosing `container` (e.g. Rust impl) type name — turns a free
        `func` node into a method of that type."""
        p = n.parent
        while p is not None:
            if p.type in contk:
                tn = field(p, "type") or field(p, "name")
                if tn is not None:
                    return first_ident(tn) or txt(tn)
            p = p.parent
        return ""

    def class_owner(n) -> str:
        """Nearest enclosing class — for method node types that nest inside a class
        body (Java)."""
        p = n.parent
        while p is not None:
            if p.type in classk:
                nm = field(p, "name")
                if nm is not None:
                    return txt(nm)
            p = p.parent
        return ""

    def go_receiver(n) -> str:
        # Attribute to the receiver TYPE (Report), not the receiver variable (r):
        # `func (r Report) Print()` → method "Report.Print". Pointer receivers
        # `(r *Report)` nest the type_identifier under a pointer_type — first_ident
        # finds it either way.
        recv = field(n, "receiver")
        return first_ident(recv, ("type_identifier",), 4) if recv is not None else ""

    syms, calls = res["symbols"], res["calls"]
    stack = [tree.root_node]
    while stack:
        n = stack.pop()
        t = n.type
        if t in funck:
            nm = name_of(n)
            if nm:
                owner = container_owner(n)        # Rust: fn inside impl → method
                full = f"{owner}.{nm}" if owner else nm
                syms.append({"kind": "method" if owner else "function", "name": full,
                             "signature": sig_of(n), "lineno": n.start_point[0] + 1,
                             "summary": summary_of(n),
                             "logic": _text_logic(full, sig_of(n), txt(n))})
                calls.extend((full, c) for c in callees(n))
        elif t in methk:
            nm = name_of(n)
            if nm:
                owner = go_receiver(n) if lang == "go" else class_owner(n)
                full = f"{owner}.{nm}" if owner else nm
                # A "method" node with no enclosing type is a free function
                # (e.g. a top-level Ruby `def`).
                syms.append({"kind": "method" if owner else "function", "name": full,
                             "signature": sig_of(n), "lineno": n.start_point[0] + 1,
                             "summary": summary_of(n),
                             "logic": _text_logic(full, sig_of(n), txt(n))})
                calls.extend((full, c) for c in callees(n))
        elif t in classk:
            nm = name_of(n)
            if nm:
                syms.append({"kind": "class", "name": nm, "bases": [],
                             "signature": sig_of(n), "lineno": n.start_point[0] + 1,
                             "summary": summary_of(n), "logic": {"role": "class"}})
        elif t in importk:
            mod = txt(n)
            # Pull the path/module token out of the import statement.
            for nm_kind in ("interpreted_string_literal", "string_literal", "string_content",
                            "system_lib_string", "scoped_identifier", "identifier"):
                got = first_ident(n, (nm_kind,), 4)
                if got:
                    mod = got
                    break
            mod = mod.strip().strip('"<>;`\' ').replace("use ", "").strip()
            if mod:
                res["imports"].append(mod)
        for ch in n.named_children:
            stack.append(ch)
    return res


# Precise, deterministic NODE extractors, keyed by file suffix. A language with a
# parser here gets exact symbols + AST edges for free. Everything ELSE is handled
# by the language-agnostic, evidence-grounded LLM edge extractor (infer_relations)
# — so adding a language is registering an extractor here, never a core edit, and a
# language with no extractor still gets a graph (just LLM-derived, not AST-derived).
# JS/TS share one tree-sitter extractor; the grammar is chosen per suffix.
_NODE_EXTRACTORS = {
    ".py": _extract_python,
    ".go": _extract_ts_generic, ".rs": _extract_ts_generic,
    ".java": _extract_ts_generic, ".c": _extract_ts_generic, ".h": _extract_ts_generic,
    ".cpp": _extract_ts_generic, ".cc": _extract_ts_generic, ".cxx": _extract_ts_generic,
    ".hpp": _extract_ts_generic, ".hh": _extract_ts_generic, ".rb": _extract_ts_generic,
    # Resolved through the language pack. THIS table is what _extract_nodes
    # dispatches on — a suffix present in _TS_GENERIC_BY_SUFFIX but absent here
    # silently returns _EMPTY_EXTRACT, which is how a language can look
    # "supported" in one table and produce nothing at all.
    ".cs": _extract_ts_generic, ".php": _extract_ts_generic,
    ".kt": _extract_ts_generic, ".kts": _extract_ts_generic,
    ".swift": _extract_ts_generic, ".scala": _extract_ts_generic,
    ".lua": _extract_ts_generic, ".sh": _extract_ts_generic,
    ".js": _extract_js_ts, ".jsx": _extract_js_ts, ".mjs": _extract_js_ts,
    ".cjs": _extract_js_ts, ".ts": _extract_js_ts, ".tsx": _extract_js_ts,
}
_EMPTY_EXTRACT = {"symbols": [], "imports": [], "from_imports": [], "calls": []}


def _extract_nodes(fp: Path, root: Optional[Path] = None) -> dict:
    fn = _NODE_EXTRACTORS.get(fp.suffix.lower())
    return fn(fp, root) if fn else dict(_EMPTY_EXTRACT)


def _ast_available(suffix: str) -> bool:
    """Whether this build can ACTUALLY produce AST facts for `suffix`.

    Registration is not availability. The LLM edge extractor suppresses the
    structural relation types (imports/calls/inherits) for a file whose language
    has an AST extractor, so that an inferred guess can never contradict a
    parsed fact. Deciding that on the registry alone was right while every
    registered language shipped its grammar — and became wrong the moment
    languages were registered whose grammar is an optional install.

    A repo whose PHP grammar is absent would then get NEITHER parsed edges nor
    inferred ones: strictly worse than before the language was declared at all.
    So the question asked here is "is there a parser", not "is there an entry".
    """
    fn = _NODE_EXTRACTORS.get(suffix)
    if fn is None:
        return False
    if fn is not _extract_ts_generic:
        return True                      # Python / JS-TS extractors are always present
    lang = _TS_GENERIC_BY_SUFFIX.get(suffix)
    return bool(lang and _ts_parser(lang))


def _file_hash(fp: Path) -> str:
    """A file's identity for cache purposes: its CONTENT.

    Not mtime, and not size+mtime. A fresh clone, a branch checkout and a
    restored backup all rewrite mtimes on files whose content never changed —
    which is exactly when a cache is most valuable and an mtime check helps
    least. blake2b at 16 bytes is faster than sha256 and far past what a
    collision would need to be to matter here.
    """
    try:
        h = hashlib.blake2b(digest_size=16)
        with fp.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""          # unreadable → always a miss, never a false hit


def _resolve_import(module: str, known_files: set[str]) -> Optional[str]:
    """Map a dotted module name to an internal file path, or None if it's external
    (stdlib / third-party). Keeping only internal edges makes the graph about the
    user's own architecture, not 'everything imports os'."""
    if not module:
        return None
    # Already a repo-relative file path (e.g. the JS extractor pre-resolves
    # './x' → 'src/x.ts' against the filesystem) → pass it straight through.
    if module in known_files:
        return module
    base = "/".join(module.split("."))
    # '' = flat layout; 'src/'/'lib/' = the common packaging layouts where the
    # import path ('app.y') doesn't include the source root ('src/app/y.py').
    for prefix in ("", "src/", "lib/"):
        for cand in (f"{prefix}{base}.py", f"{prefix}{base}/__init__.py"):
            if cand in known_files:
                return cand
    return None


def _file_summary(path: Path, rel: str, n_symbols: int) -> str:
    ext = path.suffix.lstrip(".") or "file"
    try:
        if path.suffix == ".py":
            doc = _first_doc_line(ast.parse(path.read_text(encoding="utf-8-sig", errors="replace")))
            if doc:
                return doc
    except Exception:
        pass
    try:
        n_lines = sum(1 for _ in path.open("r", encoding="utf-8", errors="replace"))
    except Exception:
        n_lines = 0
    sym = f" · {n_symbols} symbols" if n_symbols else ""
    return f"{ext} · {n_lines} lines{sym}"


# ── operational signals (B) + cross-language endpoint linkage (C) ─────────────
# Connect code to its OPERATIONAL WORLD and to ITSELF across languages, by scanning
# raw file text for high-precision patterns — LANGUAGE-AGNOSTIC (no parser), so it
# runs on any file in any language. Produces:
#   env:VAR  nodes  ← reads_env       (what config a file needs)
#   route:/p nodes  ← exposes (backend handler) + calls_endpoint (frontend fetch)
#                     — the SHARED route node is what links frontend↔backend (C).
# Test→target edges are derived from the call/import graph by path convention.
_ENV_PATS = [
    r"getenv\(\s*['\"`]([A-Z][A-Z0-9_]{2,})",
    r"environ\.get\(\s*['\"`]([A-Z][A-Z0-9_]{2,})",
    r"environ\[\s*['\"`]([A-Z][A-Z0-9_]{2,})",
    r"process\.env\.([A-Z][A-Z0-9_]{2,})",
    r"process\.env\[\s*['\"`]([A-Z][A-Z0-9_]{2,})",
]
_RE_ENV = re.compile("|".join(_ENV_PATS))
# Backend route registration (aiohttp add_*, flask/fastapi @x.method / @x.route).
_RE_ROUTE_EXPOSE = re.compile(
    r"add_(?:get|post|put|delete|patch|route|head|options|view)\(\s*['\"`]([^'\"`]+)"
    r"|@\w+\.(?:get|post|put|delete|patch|route)\(\s*['\"`]([^'\"`]+)")
# Frontend endpoint calls (fetch / apiFetch / axios.method).
_RE_ROUTE_CALL = re.compile(
    r"(?:fetch|apiFetch)\(\s*[`'\"]([^`'\"]+)"
    r"|axios\.(?:get|post|put|delete|patch)\(\s*[`'\"]([^`'\"]+)")


def _normalize_route(p: str) -> str:
    """Canonicalize an endpoint path so the SAME route written differently on the
    frontend and backend matches: strip query + a leading template prefix, collapse
    path params ({id}/<id>/:id/${id}) to '*'. Only absolute (/...) paths qualify."""
    p = (p or "").split("?")[0].strip()
    p = re.sub(r"^\$\{[^}]*\}", "", p)            # fetch(`${API_BASE}/api/x`) → /api/x
    if not p.startswith("/"):
        return ""
    p = re.sub(r"\$\{[^}]*\}", "*", p)
    p = re.sub(r"\{[^/}]*\}", "*", p)
    p = re.sub(r"<[^/>]*>", "*", p)
    p = re.sub(r":\w+", "*", p)
    return p.rstrip("/") or "/"


def _scan_operational(text: str) -> dict:
    """High-precision operational signals from raw text (any language)."""
    if not text:
        return {"env": set(), "expose": set(), "call": set()}
    env = {next(g for g in m.groups() if g) for m in _RE_ENV.finditer(text)}
    expose, call = set(), set()
    for m in _RE_ROUTE_EXPOSE.finditer(text):
        np = _normalize_route(next((g for g in m.groups() if g), ""))
        if np:
            expose.add(np)
    for m in _RE_ROUTE_CALL.finditer(text):
        np = _normalize_route(next((g for g in m.groups() if g), ""))
        if np:
            call.add(np)
    return {"env": env, "expose": expose, "call": call}


def git_ignored(root: str | Path) -> set:
    """Paths git has been told are NOT source, as repo-relative prefixes.

    A knowledge graph should describe the repository, not its build output. This
    repo's own `npm/payload/` is a verbatim copy of 38 files already indexed, so
    every symbol in them was counted twice and impact analysis reported doubled
    blast radius — `core/novgraph.py` listed `npm/payload/core/novgraph_bridge.py`
    among its dependants.

    IGNORED, NOT UNTRACKED. The distinction is the whole point: an ignored file
    is one the user has DECLARED generated or vendored, while an untracked file
    is usually one they are writing right now — and a graph that cannot see the
    file you just created is worse than one carrying a few copies.

    Using .gitignore rather than a hardcoded list means this works on `dist/`,
    `vendor/`, `target/`, `.venv/`, or whatever a project calls its output,
    with no configuration and no per-language rules. Empty for a non-git
    directory, which degrades to exactly the previous behaviour.
    """
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--others", "--ignored",
             "--exclude-standard", "--directory"],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace")
        if r.returncode != 0:
            return set()
    except Exception:
        return set()
    return {ln.strip().rstrip("/") for ln in r.stdout.splitlines() if ln.strip()}


def _codebase_exists(key: str) -> bool:
    """Has THIS account already indexed this codebase? One indexed read, so the
    breadth cap can tell a new codebase from a refresh without loading the list
    twice on the hot path."""
    con = _db()
    try:
        return con.execute("SELECT 1 FROM codebases WHERE codebase=? LIMIT 1",
                           (key,)).fetchone() is not None
    except Exception:
        return True     # unknown -> treat as existing: never block on a bad read
    finally:
        con.close()


def index_codebase(root: str | Path | None = None, display: str = "") -> dict:
    """Walk a codebase and (re)build its structure layer. READ-ONLY: it never
    modifies the code, only the index. Returns a small report."""
    if root is None:
        _, root = active_codebase()
    given = Path(root).resolve()
    only_rel: str | None = None
    if given.is_file():
        if given.suffix.lower() not in _CODE_EXTS:
            return {"codebase": _codebase_key(given), "display": given.name,
                    "files": 0, "symbols": 0,
                    "error": "That file type is not indexed. Pick source code or a project folder."}
        only_rel = given.name
        key = _codebase_key(given)
        root = given.parent
        display = display or given.name
    else:
        root = given
        key = _codebase_key(root)
    # A vanished root (deleted repo, unmounted drive) must NEVER wipe the stored
    # index — the walk would see zero files and the DELETEs below would erase
    # everything we know about that codebase.
    if not root.is_dir():
        return {"codebase": key, "display": display or Path(key).name,
                "files": 0, "symbols": 0, "error": "root does not exist"}

    con = _db()
    n_files = n_symbols = 0
    truncated = False
    try:
        # Preserve a previously-set display name on reindex/sync (don't reset it
        # to the folder basename just because this call didn't pass one).
        _row = con.execute(
            "SELECT display, structure_algo FROM codebases WHERE codebase=?", (key,)).fetchone()
        if not display and _row and _row[0]:
            display = _row[0]
        algo_valid = bool(_row and _row[1] == _STRUCTURE_ALGO)

        # Per-file node diffing (below) replaces the old blanket wipe-and-rebuild.
        # Snapshot what the graph knows BEFORE anything changes, so the diff can be
        # computed by comparing against it once each file has been (re)processed.
        old_rows = con.execute(
            "SELECT kind, path, name FROM nodes WHERE codebase=?", (key,)).fetchall()
        old_paths = {p for k, p, _n in old_rows if k == "file"}
        old_syms_by_path: dict[str, set[tuple[str, str]]] = {}
        for k, p, n in old_rows:
            if k != "file":
                old_syms_by_path.setdefault(p, set()).add((k, n))

        # Rebuild only the deterministic AST edges (source='static'). co_change
        # (source='git') and the LLM-inferred semantic ontology (source='inferred')
        # are NOT touched here — they survive a structure reindex and are managed by
        # rebuild_cochange / infer_relations. This is what lets the ontology GROW
        # dynamically without each reindex wiping the learned semantic layer. Edge
        # resolution (calls/inherits/imports_symbol) is inherently global — a new
        # symbol in one file can change how a call in another file resolves — so it
        # stays a full rebuild each run; it is cheap dictionary work over the parse
        # cache, not the expensive step. True incrementality lives at the node
        # (symbol) layer below, handled per file.
        con.execute("DELETE FROM edges WHERE codebase=? AND source='static'", (key,))

        # Pass 1 — collect every code file (for import resolution against real paths).
        ignored = git_ignored(root)
        coded: list[tuple[Path, str]] = []
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = str(Path(dirpath).relative_to(root)).replace("\\", "/")
            rel_dir = "" if rel_dir == "." else rel_dir
            dirnames[:] = [d for d in dirnames
                           if d not in _SKIP_DIRS
                           and not d.startswith(".") and not d.endswith(".egg-info")
                           and f"{rel_dir}/{d}".lstrip("/") not in ignored]
            if truncated:
                break
            if only_rel:
                dirnames[:] = []
            for fn in filenames:
                fp = Path(dirpath) / fn
                if fp.suffix.lower() not in _CODE_EXTS:
                    continue
                rel = str(fp.relative_to(root)).replace("\\", "/")
                if only_rel and rel != only_rel:
                    continue
                if rel in ignored:
                    continue
                try:
                    if fp.stat().st_size > _MAX_FILE_BYTES:
                        continue
                except Exception:
                    continue
                if _looks_generated(fp):
                    continue
                coded.append((fp, rel))
                if len(coded) >= _MAX_FILES:
                    truncated = True
                    break
        known_files = {rel for _, rel in coded}

        # Pass 2 — nodes + contains/imports edges; defer inherits/calls until all
        # symbols are known (call resolution needs the global symbol index).
        class_index: dict[str, list[str]] = {}          # class name → [node ids]
        pending_inherits: list[tuple[str, list[str]]] = []  # (class node id, base names)
        methods_by_class: dict[str, set[str]] = {}       # class node id → {method short names}
        node_kind: dict[str, str] = {}                   # node id → kind
        sym_logic: dict[str, dict] = {}                  # node id → its logic dict
        sym_by_short: dict[str, list[str]] = {}          # short name → [node ids]
        file_imports: dict[str, dict[str, tuple[str, str]]] = {}  # rel → {local: (module, orig)}
        file_calls: dict[str, list[tuple[str, str]]] = {}        # rel → [(caller, callee_short)]
        edges: list[tuple[str, str, str]] = []           # (src, dst, type)
        resource_nodes: dict[str, str] = {}              # 'env:X'/'route:/p' → kind
        # The parse cache for this codebase, read once. Re-parsing is the whole
        # cost of an index run; everything after it is dictionary work.
        #
        # TWO SEPARATE QUESTIONS, deliberately not conflated: "what rows does
        # file_extract have" (raw_cache — always the true DB state, needed below
        # to prune rows for files that vanished) vs "which of those may this run
        # actually REUSE" (cached — gated on algo_valid). Collapsing them into one
        # dict used to mean an algo-mismatch run, by emptying `cached` to force a
        # full reparse, ALSO silently emptied the set stale_cache pruning reads
        # from — so a file deleted in the same run that bumped the resolver
        # generation kept its cache row forever, one run later than every other
        # deletion. Never trusted for REUSE across a resolver-generation bump —
        # a fast-path skip against an outdated extraction shape would silently
        # serve a wrong answer instead of an absent one — but staleness pruning
        # needs the real row set regardless.
        raw_cache: dict[str, tuple] = {
            r[0]: (r[1], r[2], r[3], r[4]) for r in con.execute(
                "SELECT path, hash, extract, ops, summary FROM file_extract "
                "WHERE codebase=?", (key,))}
        cached: dict[str, tuple] = raw_cache if algo_valid else {}
        reused = parsed = 0
        fresh_hashes: dict[str, str] = {}
        diff_added_files: list[str] = []
        diff_changed_files: list[str] = []
        diff_added_syms: list[str] = []
        diff_removed_syms: list[str] = []

        for fp, rel in coded:
            digest = _file_hash(fp)
            hit = cached.get(rel)
            fsum = None
            reused_file = False
            if digest and hit and hit[0] == digest:
                # Unchanged since it was last parsed. The stored extract is a
                # pure function of the bytes, so reusing it is not an
                # approximation — it is the same answer, not computed twice.
                ext = _loads(hit[1]) or dict(_EMPTY_EXTRACT)
                _ops = _loads(hit[2]) or {}
                _op = {k: set(_ops.get(k) or []) for k in ("env", "expose", "call")}
                fsum = hit[3]
                reused += 1
                reused_file = True
            else:
                # Fault isolation: one pathological file (grammar edge case, filesystem
                # race, malformed extractor output) degrades to an unindexed file —
                # it must never abort the whole codebase's index.
                try:
                    ext = _extract_nodes(fp, root)
                except Exception:
                    ext = dict(_EMPTY_EXTRACT)
                # Operational signals (B) + endpoint linkage (C): scan raw text, link the
                # file to env/route resource nodes. The shared route node connects a
                # frontend caller to its backend handler across languages.
                try:
                    _op = _scan_operational(fp.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    _op = {"env": set(), "expose": set(), "call": set()}
                parsed += 1
            if digest:
                fresh_hashes[rel] = digest
            symbols = [s for s in ext["symbols"]
                       if isinstance(s, dict) and s.get("kind") and s.get("name")]
            if not reused_file:
                # Diff against the pre-run snapshot, then clear this file's own
                # rows before reinserting — a reused file's rows are never
                # touched at all, which is the point.
                new_syms = {(s["kind"], s["name"]) for s in symbols}
                old_syms = old_syms_by_path.get(rel, set())
                if rel not in old_paths:
                    diff_added_files.append(rel)
                elif new_syms != old_syms:
                    diff_changed_files.append(rel)
                diff_added_syms.extend(f"{rel}#{nm}" for _k, nm in sorted(new_syms - old_syms))
                gone_syms = old_syms - new_syms
                diff_removed_syms.extend(f"{rel}#{nm}" for _k, nm in sorted(gone_syms))
                con.execute("DELETE FROM nodes WHERE codebase=? AND path=?", (key, rel))
                con.execute("DELETE FROM node_fts WHERE codebase=? AND path=?", (key, rel))
                # A renamed/removed symbol's embedding is dead weight forever
                # otherwise — semantic_search's JOIN against `nodes` already hides
                # it from results, but nothing ever reclaimed the row. Symbol-level
                # (not file-level): a file that only ADDS a function must not force
                # re-embedding of the functions already in it that didn't change.
                if gone_syms:
                    con.executemany(
                        "DELETE FROM node_vec WHERE codebase=? AND path=? AND name=?",
                        [(key, rel, nm) for _k, nm in gone_syms])
            for _v in _op["env"]:
                rid = f"env:{_v}"; resource_nodes[rid] = "env"; edges.append((rel, rid, "reads_env"))
            for _p in _op["expose"]:
                rid = f"route:{_p}"; resource_nodes[rid] = "route"; edges.append((rel, rid, "exposes"))
            for _p in _op["call"]:
                rid = f"route:{_p}"; resource_nodes[rid] = "route"; edges.append((rel, rid, "calls_endpoint"))
            file_imports[rel] = {loc: (mod, orig) for (loc, mod, orig) in ext["from_imports"]}
            file_calls[rel] = ext["calls"]
            if fsum is None:
                # Re-derived only on a miss. This re-parses the file to find a
                # module docstring, so leaving it outside the cache kept every
                # Python file being parsed a SECOND time on a warm run —
                # 417 needless ast.parse calls here, and the reason the first
                # measured speedup was half what it should have been.
                fsum = _file_summary(fp, rel, len(symbols))
                if digest:
                    con.execute(
                        "INSERT OR REPLACE INTO file_extract"
                        "(codebase,path,hash,extract,ops,summary) VALUES(?,?,?,?,?,?)",
                        (key, rel, digest, json.dumps(ext, default=list),
                         json.dumps({k: sorted(v) for k, v in _op.items()}), fsum))
            if not reused_file:
                con.execute(
                    "INSERT OR REPLACE INTO nodes(codebase,kind,path,name,signature,summary,lineno)"
                    " VALUES(?,?,?,?,?,?,?)", (key, "file", rel, "", "", fsum, 0))
                con.execute("INSERT INTO node_fts(codebase,kind,path,name,body) VALUES(?,?,?,?,?)",
                            (key, "file", rel, "", f"{rel} {fsum}"))
            n_files += 1
            for s in symbols:
                lg = s.get("logic") or {}
                sig, summ, line = s.get("signature", ""), s.get("summary", ""), s.get("lineno", 0)
                if not reused_file:
                    con.execute(
                        "INSERT OR REPLACE INTO nodes(codebase,kind,path,name,signature,summary,lineno,logic)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (key, s["kind"], rel, s["name"], sig, summ, line,
                         json.dumps(lg) if lg else ""))
                    # role + effects go into the search body so 'pure functions' / 'io'
                    # / 'endpoint' become findable, not just names.
                    lg_terms = " ".join([lg.get("role", "")] + lg.get("effects", []) +
                                        (["raises"] + lg.get("raises", []) if lg.get("raises") else []))
                    con.execute("INSERT INTO node_fts(codebase,kind,path,name,body) VALUES(?,?,?,?,?)",
                                (key, s["kind"], rel, s["name"],
                                 f"{s['name']} {sig} {summ} {rel} {lg_terms}"))
                n_symbols += 1
                sym_id = f"{rel}#{s['name']}"
                node_kind[sym_id] = s["kind"]
                if lg:
                    sym_logic[sym_id] = lg
                sym_by_short.setdefault(s["name"].split(".")[-1], []).append(sym_id)
                # contains: class → method (the method name is 'Class.method'), else file → symbol
                if s["kind"] == "method" and "." in s["name"]:
                    cls_short, m_short = s["name"].split(".", 1)
                    parent = f"{rel}#{cls_short}"
                    edges.append((parent, sym_id, "contains"))
                    methods_by_class.setdefault(parent, set()).add(m_short)
                else:
                    edges.append((rel, sym_id, "contains"))
                if s["kind"] == "class":
                    class_index.setdefault(s["name"], []).append(sym_id)
                    if s.get("bases"):
                        pending_inherits.append((sym_id, s["bases"]))
            # imports: file → internal file only
            for mod in dict.fromkeys(ext["imports"]):      # de-dup, preserve order
                tgt = _resolve_import(mod, known_files)
                if tgt and tgt != rel:
                    edges.append((rel, tgt, "imports"))

        # inherits: resolve base names to a class node, only when unambiguous.
        # overrides: Child.m → Base.m when the child re-defines a base method —
        # the OO fact that makes 'change Base.m' impact analysis reach the child.
        for cls_id, bases in pending_inherits:
            for base in bases:
                hits = class_index.get(base)
                if hits and len(hits) == 1 and hits[0] != cls_id:
                    base_id = hits[0]
                    edges.append((cls_id, base_id, "inherits"))
                    shared = (methods_by_class.get(cls_id, set())
                              & methods_by_class.get(base_id, set()))
                    for m in shared:
                        edges.append((f"{cls_id}.{m}", f"{base_id}.{m}", "overrides"))

        # imports_symbol: file → the specific symbol it imports (richer than file→file).
        for rel, imps in file_imports.items():
            for _local, (mod, orig) in imps.items():
                modfile = _resolve_import(mod, known_files)
                if modfile and modfile != rel and f"{modfile}#{orig}" in node_kind:
                    edges.append((rel, f"{modfile}#{orig}", "imports_symbol"))

        # calls / instantiates: the call graph. Resolve each callee short-name with
        # import-aware → same-file → globally-unique precedence (high precision, low
        # noise). A call to a class is recorded as 'instantiates'. Cross-file calls
        # also add a file-level 'calls' edge so the zoomed-out overview shows coupling.
        for rel, calls in file_calls.items():
            imps = file_imports.get(rel, {})
            for caller, callee in calls:
                caller_id = rel if not caller else f"{rel}#{caller}"
                target = None
                if rel.endswith(".py"):
                    # Resolve Python names lexically. An arbitrary receiver's
                    # method is not a globally unique function of that name.
                    parts = caller.split(".")
                    if callee.startswith(("self.", "cls.")):
                        callee = callee.split(".", 1)[1]
                        parts = parts[:-1]
                    for depth in range(len(parts), -1, -1):
                        scoped = ".".join(parts[:depth] + [callee])
                        candidate = f"{rel}#{scoped}"
                        if candidate in node_kind:
                            target = candidate
                            break
                if not target and "." in callee and rel.endswith(".py"):
                    receiver, member = callee.split(".", 1)
                    if receiver in imps:
                        mod, orig = imps[receiver]
                        modfile = _resolve_import(".".join(filter(None, (mod, orig))), known_files)
                        candidate = f"{modfile}#{member}"
                        if candidate in node_kind:
                            target = candidate
                if not target and callee in imps:                    # imported name
                    mod, orig = imps[callee]
                    modfile = _resolve_import(mod, known_files)
                    if modfile and f"{modfile}#{orig}" in node_kind:
                        target = f"{modfile}#{orig}"
                if not target and "." in caller and not rel.endswith(".py"):  # 2 — same class
                    cand = f"{rel}#{caller.split('.', 1)[0]}.{callee}"
                    if cand in node_kind:
                        target = cand
                if not target and not rel.endswith(".py"):          # 3 — same file
                    same = [n for n in sym_by_short.get(callee, []) if n.split("#")[0] == rel]
                    if f"{rel}#{callee}" in node_kind:
                        target = f"{rel}#{callee}"
                    elif len(same) == 1:
                        target = same[0]
                if not target and not rel.endswith(".py"):          # 4 — globally unique
                    g = sym_by_short.get(callee, [])
                    if len(g) == 1:
                        target = g[0]
                if target and target != caller_id:
                    etype = "instantiates" if node_kind.get(target) == "class" else "calls"
                    edges.append((caller_id, target, etype))
                    cf, tf = caller_id.split("#")[0], target.split("#")[0]
                    if cf != tf:
                        edges.append((cf, tf, "calls"))             # file-level for overview

        # Operational resource nodes (env/route) — part of the deterministic static
        # layer, rebuilt each index alongside the AST nodes.
        #
        # Unlike a symbol, a resource node has no single owning file — env:X can
        # be read by ten files, route:/p can be both exposed and called from
        # different ones — so the per-file cleanup above (DELETE ... WHERE
        # path=rel) never touches these rows: their `path` is the resource's own
        # key, never rel. `nodes` stays correct regardless, because INSERT OR
        # REPLACE upserts it. node_fts is a virtual FTS5 table with no such
        # uniqueness to replace against, so a plain INSERT here — run once per
        # file that references the resource, forever, across every reindex —
        # accumulated one duplicate row per prior pass (measured: ~11x on a
        # repo reindexed about that many times). Delete this resource's own
        # rows first so the insert below is an upsert in effect, matching
        # `nodes`; also self-heals every duplicate already sitting in an
        # existing database the next time that resource is touched.
        for rid, rkind in resource_nodes.items():
            label = rid.split(":", 1)[1]
            con.execute(
                "INSERT OR REPLACE INTO nodes(codebase,kind,path,name,signature,summary,lineno)"
                " VALUES(?,?,?,?,?,?,?)", (key, rkind, rid, "", "", label, 0))
            con.execute("DELETE FROM node_fts WHERE codebase=? AND kind=? AND path=? AND name=?",
                        (key, rkind, rid, ""))
            con.execute("INSERT INTO node_fts(codebase,kind,path,name,body) VALUES(?,?,?,?,?)",
                        (key, rkind, rid, "", f"{rid} {label}"))

        # Test → target edges (B): a test file's calls/imports to NON-test code mean
        # it verifies that code. Derived from the graph by path convention — language-
        # agnostic ("what tests this?"). Excludes resource nodes.
        for (s, d, t) in list(edges):
            if t in ("calls", "imports_symbol"):
                sf, df = s.split("#")[0], d.split("#")[0]
                if (_is_test_file(sf) and not _is_test_file(df)
                        and not df.startswith(("env:", "route:"))):
                    edges.append((sf, d, "tests"))

        # TRANSITIVE BEHAVIOUR — the deep contract of every function. A symbol's
        # own effects only say what its body does; what it DOES fundamentally
        # includes everything reachable through its calls (a "pure-looking" wrapper
        # around a DB write IS a db-toucher). Fixpoint-propagate provable effects
        # up the call graph and store the closure as logic.effects_transitive.
        # Instantiating a class pulls in its constructor's effects.
        call_adj: dict[str, set[str]] = {}
        for (s, d, t) in edges:
            if t in ("calls", "instantiates") and "#" in s and "#" in d:
                call_adj.setdefault(s, set()).add(d)
        for nid, k in node_kind.items():
            if k == "method" and nid.endswith(".__init__"):
                cls_id = nid.rsplit(".", 1)[0]
                if node_kind.get(cls_id) == "class":
                    call_adj.setdefault(cls_id, set()).add(nid)
        eff: dict[str, set[str]] = {nid: set(lg.get("effects") or [])
                                    for nid, lg in sym_logic.items()}
        for _ in range(30):                       # bounded: effect kinds are few, sets only grow
            changed = False
            for s, ds in call_adj.items():
                base = eff.setdefault(s, set())
                before = len(base)
                for d in ds:
                    base |= eff.get(d, set())
                if len(base) != before:
                    changed = True
            if not changed:
                break
        for nid, lg in sym_logic.items():
            closure = eff.get(nid, set())
            if closure - set(lg.get("effects") or []):    # calls add something new
                lg["effects_transitive"] = sorted(closure)
                path, name = nid.split("#", 1)
                con.execute("UPDATE nodes SET logic=? WHERE codebase=? AND path=? AND name=?",
                            (json.dumps(lg), key, path, name))

        # Aggregate duplicates into the weight: 12 call sites from a.py into b.py
        # become ONE edge of weight 12 — real coupling strength, which centrality,
        # graph ordering and connections ranking all consume.
        from collections import Counter
        con.executemany(
            "INSERT OR IGNORE INTO edges(codebase,src,dst,type,weight) VALUES(?,?,?,?,?)",
            [(key, s, d, t, w) for (s, d, t), w in Counter(edges).items()])
        # Cache rows for files that no longer exist. Left alone they would grow
        # without bound across renames and deletions — and on a TRUNCATED run
        # the walk stopped early, so "not seen" does not mean "gone" and
        # pruning would throw away work that is still valid.
        if not truncated:
            stale_cache = [p for p in raw_cache if p not in fresh_hashes]
            if stale_cache:
                con.executemany(
                    "DELETE FROM file_extract WHERE codebase=? AND path=?",
                    [(key, p) for p in stale_cache])
        # Nodes for files that vanished from disk since the pre-run snapshot.
        # Same truncation guard as the cache cleanup above — a capped walk must
        # never mistake "not reached yet" for "deleted".
        diff_removed_files: list[str] = []
        if not truncated:
            gone = old_paths - known_files
            if gone:
                con.executemany("DELETE FROM nodes WHERE codebase=? AND path=?",
                                [(key, p) for p in gone])
                con.executemany("DELETE FROM node_fts WHERE codebase=? AND path=?",
                                [(key, p) for p in gone])
                con.executemany("DELETE FROM node_vec WHERE codebase=? AND path=?",
                                [(key, p) for p in gone])
                for p in gone:
                    diff_removed_files.append(p)
                    diff_removed_syms.extend(
                        f"{p}#{nm}" for _k, nm in sorted(old_syms_by_path.get(p, set())))
        # The node table has just been rebuilt from what is actually on disk, so
        # this is the one moment the live file set is authoritative. Static edges
        # were rebuilt with it, but co_change (source='git') and the LLM-inferred
        # relations (source='inferred') deliberately SURVIVE a reindex — which is
        # what lets them name a file this pass just removed.
        _prune_orphan_edges(con, key)
        # A scoped upsert, not a full-row INSERT OR REPLACE: the latter deletes+
        # reinserts the whole row on conflict, which would silently reset
        # `ontology_sig` (owned by infer_relations) back to '' on every single
        # structure reindex — wiping ontology-coverage history for a reason that
        # has nothing to do with it.
        con.execute(
            "INSERT INTO codebases(codebase,display,root,indexed_at,n_files,n_symbols,head,structure_algo)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(codebase) DO UPDATE SET"
            " display=excluded.display, root=excluded.root, indexed_at=excluded.indexed_at,"
            " n_files=excluded.n_files, n_symbols=excluded.n_symbols, head=excluded.head,"
            " structure_algo=excluded.structure_algo",
            (key, display or Path(key).name, str(root), time.time(), n_files, n_symbols,
             _git_head(root), _STRUCTURE_ALGO))
        con.commit()
    finally:
        con.close()
    rep = {"codebase": key, "display": display or Path(key).name,
           "files": n_files, "symbols": n_symbols,
           # What the run actually cost. `parsed` is the real work; `reused` is
           # what the content cache saved. On a repo being actively worked in
           # the second number should dwarf the first, and if it ever doesn't,
           # the cache is not doing its job and this says so.
           "parsed": parsed, "reused": reused,
           # What actually changed, at symbol granularity — not just how much it
           # cost to find out. Lists capped; totals are exact.
           "diff": {
               "added_files": diff_added_files[:30], "added_files_total": len(diff_added_files),
               "changed_files": diff_changed_files[:30], "changed_files_total": len(diff_changed_files),
               "removed_files": diff_removed_files[:30], "removed_files_total": len(diff_removed_files),
               "added_symbols": sorted(diff_added_syms)[:30], "added_total": len(diff_added_syms),
               "removed_symbols": sorted(diff_removed_syms)[:30], "removed_total": len(diff_removed_syms),
           }}
    if truncated:
        rep["truncated"] = True     # hit _MAX_FILES — indexed a prefix, not the whole tree
    _dashboard_ping("codebases", codebase=key)
    return rep


def sync_codebase(root: str | Path | None = None) -> dict:
    """Keep the codewiki in lockstep with git. Cheap to call on a poll: it reads
    HEAD and only does work when new commits landed — by ANYONE (you, a teammate,
    a pull, or Nexus). New commits → backfill their why-records and refresh the
    structure. This is what makes 'any change to the codebase is visible to
    Nexus' true automatically, not just on a manual reindex. Returns a small
    report; {changed: false} when HEAD hasn't moved (the common, near-zero case)."""
    if root is None:
        _, root = active_codebase()
    root = Path(root).resolve()
    key = _codebase_key(root)
    head = _git_head(root)
    if not head:
        return {"changed": False, "reason": "not a git repo"}
    con = _db()
    try:
        row = con.execute("SELECT head FROM codebases WHERE codebase=?", (key,)).fetchone()
    finally:
        con.close()
    last = row[0] if row else None
    indexed = row is not None
    if indexed and last == head:
        return {"changed": False, "head": head[:10]}
    # Reconcile the why-feed with git — robust to ANY update type. The structure
    # layer (index_codebase, below) is a full re-read of the working tree, so it is
    # always correct however HEAD moved; only the commit timeline needs care, and
    # `last..HEAD` (commits reachable from HEAD but NOT from the last-ingested one)
    # is the universal, gap-free primitive:
    #   • new commits / pull / merge  → the exact new commits, UNCAPPED (a 300-commit
    #                                    pull no longer falls outside a 200-window)
    #   • rebase / force-push / amend  → the rewritten commits (the superseded ones
    #                                    remain as the real history they were)
    #   • reset / checkout an older ref → empty range, nothing to add (already stored)
    #   • branch switch                → exactly the commits unique to the new branch
    # Only a FIRST index (no prior HEAD) seeds the recent window. INSERT OR IGNORE
    # makes every path idempotent.
    _since = last if (indexed and last) else None
    added = backfill_whys(root, since=_since).get("added", 0)
    rep = index_codebase(root)                          # refresh structure + store new head
    _dashboard_ping("why", codebase=key)
    return {"changed": True, "head": head[:10], "new_whys": added,
            "files": rep["files"], "symbols": rep["symbols"],
            "first_index": not indexed, "diff": rep.get("diff")}


_STALENESS_TTL = 20.0
_staleness_cache: dict = {}


def _current_indexed_at(key: str) -> float:
    """When this codebase was last rebuilt, by anyone. The shared clock that
    tells a memoised staleness verdict it has been superseded."""
    try:
        con = _db()
        try:
            row = con.execute("SELECT indexed_at FROM codebases WHERE codebase=?",
                              (key,)).fetchone()
        finally:
            con.close()
        return float(row[0]) if row and row[0] else 0.0
    except Exception:
        return 0.0


def index_staleness(codebase: Optional[str] = None, root: str | Path | None = None) -> dict:
    """How far the stored index has drifted from the code on disk.

    A graph that describes code which no longer exists is not slightly less
    useful — it is WRONG, and it is wrong silently, which is the failure mode a
    memory layer can least afford. An agent cannot tell a stale answer from a
    fresh one, so the drift has to be stated rather than inferred.

    Facts only, no judgement: commits behind, files changed since, and how many
    of those the graph has never seen. Cheap by construction — two git calls and
    one indexed lookup, TTL-cached — because this runs on ordinary queries.
    """
    # Resolve EXPLICITLY. `active_codebase()` follows the dashboard's selected
    # workspace, which on this machine is a sub-repo of the one the CLI runs in —
    # comparing one codebase's files against another's nodes made every file look
    # missing. Callers that know their key (the CLI bridge does) must pass it.
    key, resolved_root = _resolve_codebase(codebase) if codebase else active_codebase()
    root = Path(root or resolved_root)
    hit = _staleness_cache.get(key)
    if hit and (time.time() - hit[0]) < _STALENESS_TTL:
        # The memo is only valid against the index it was measured from. Since
        # the auto-refresh rebuilds in ANOTHER process, dropping this entry when
        # that rebuild finishes is not possible from inside it — so validate
        # against the shared clock instead. Without this a server would keep
        # reporting drift that has already been repaired, which is the very
        # stale answer the whole mechanism exists to prevent. One cheap indexed
        # lookup; the git calls are what the TTL is actually protecting.
        if _current_indexed_at(key) == (hit[1].get("indexed_at") or 0):
            return hit[1]

    con = _db()
    try:
        row = con.execute("SELECT indexed_at, head FROM codebases WHERE codebase=?",
                          (key,)).fetchone()
        known = {r[0] for r in con.execute(
            "SELECT DISTINCT path FROM nodes WHERE codebase=? AND path IS NOT NULL", (key,))}
    finally:
        con.close()
    if not row:
        return {"indexed": False, "stale": False}
    indexed_at, head = row[0], (row[1] or "")

    def _git(*args) -> str:
        try:
            r = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                               text=True, timeout=15, encoding="utf-8", errors="replace")
            return r.stdout if r.returncode == 0 else ""
        except Exception:
            return ""

    current = _git("rev-parse", "HEAD").strip()
    behind = 0
    if head and current and head != current:
        out = _git("rev-list", "--count", f"{head}..{current}").strip()
        behind = int(out) if out.isdigit() else 0

    # Files that changed since the index was built: committed since `head`, plus
    # whatever is uncommitted right now.
    changed: set = set()
    if head and current and head != current:
        changed |= {l.strip() for l in _git("diff", "--name-only", f"{head}..{current}").splitlines() if l.strip()}
    for line in _git("status", "--porcelain").splitlines():
        p = line[3:].strip().strip('"')
        if p:
            changed.add(p.split(" -> ")[-1])
    changed = {c for c in changed if Path(c).suffix.lower() in _CODE_EXTS}
    # The sharpest fact: files the graph has never seen at all. A query about one
    # of these gets nothing back, with no hint that anything is missing — so a
    # missing file counts as drift no matter when it was written.
    unknown = sorted(c for c in changed if c not in known)
    # A file the graph DOES know is only outdated if it was touched after the
    # index was built. Without this, re-indexing could never clear the warning:
    # an uncommitted file stays in `git status` forever, so it would report drift
    # against an index that had just read it.
    outdated = set()
    for c in changed:
        if c in unknown:
            continue
        try:
            if not indexed_at or (root / c).stat().st_mtime > float(indexed_at):
                outdated.add(c)
        except OSError:
            outdated.add(c)          # vanished/unreadable → assume drift
    changed = set(unknown) | outdated

    res = {
        "indexed": True, "indexed_at": indexed_at, "head": head[:10],
        "current_head": current[:10], "behind": behind,
        "changed_since": len(changed), "unindexed_files": unknown[:10],
        "unindexed": len(unknown),
        # Two distinct failures, both real: a file the graph has never seen
        # answers with SILENCE, and a file changed since indexing answers with
        # OUTDATED symbols. Neither is distinguishable from a correct answer by
        # whoever asked, so both count as stale.
        "stale": bool(behind or unknown or changed),
    }
    _staleness_cache[key] = (time.time(), res)
    return res


def describe_staleness(st: dict, refreshing: bool = False) -> str:
    """One line a human or an agent can act on, or '' when the index is current.

    `refreshing` swaps the advice for a statement of fact: telling an agent to
    run `novgraph index` is wrong when the refresh is already under way, and an
    instruction that is not needed is just noise the agent has to evaluate.
    """
    if not st.get("indexed") or not st.get("stale"):
        return ""
    bits = []
    if st.get("behind"):
        bits.append(f"{st['behind']} commit{'s' if st['behind'] != 1 else ''} behind")
    if st.get("unindexed"):
        sample = ", ".join(st["unindexed_files"][:3])
        more = st["unindexed"] - min(3, st["unindexed"])
        bits.append(f"{st['unindexed']} file{'s' if st['unindexed'] != 1 else ''} "
                    f"NOT in the graph ({sample}{f', +{more} more' if more else ''})")
    outdated = st.get("changed_since", 0) - st.get("unindexed", 0)
    if outdated > 0:
        bits.append(f"{outdated} changed since indexing (symbols may be out of date)")
    tail = (" — refreshing now; the next query will be current."
            if refreshing else " — run `novgraph index` to refresh.")
    return ("INDEX IS STALE: " + "; ".join(bits) + tail) if bits else ""


# --------------------------------------------------------------- auto-refresh
# A memory layer that KNOWS it has gone stale and then waits to be told to fix
# itself is only half a memory layer. The agents that consume it work
# continuously — every file they write widens the drift — so "run `codewiki
# index`" is advice addressed to nobody. The refresh has to run itself.
#
# Deliberately a FULL reindex, not an incremental one over the drifted files:
# call and inheritance resolution need the global symbol index (`sym_by_short`,
# `class_index`), so re-parsing only what changed produces confidently WRONG
# call edges — the single failure a memory layer cannot afford, because the
# agent asking has no way to tell a wrong edge from a right one. Correctness
# over speed, with the cost moved off the query path onto a background thread.
#
# Off the query path is the whole point: an agent's `why`/`connections` call
# must never block on a reindex, so the current answer is served immediately
# (still flagged stale) and the NEXT one is current.
#
# THE REFRESH MUST OUTLIVE THE CALLER. The consumer this exists for is a
# ONE-SHOT process: `novgraph overview` prints its answer and exits in well
# under a second, while a reindex takes seconds to minutes depending on the
# repo. A background *thread* is killed when that process exits — silently, and
# without running its cleanup — so the rebuild never finished, `indexed_at`
# never advanced, the debounce never engaged, and every subsequent call started
# another doomed rebuild while promising "the next query will be current". The
# work therefore runs in a DETACHED SUBPROCESS, which the operating system keeps
# alive after its parent is gone. Threads remain the fallback for the callers
# that genuinely outlive the work (the API server, the packaged app).
#
# Nothing here knows what it is indexing: sizes, languages and layouts differ
# per codebase, so the coordination is expressed in time and in claims, never in
# an assumption about how long a particular repo takes.
_REFRESH_MIN_INTERVAL = 300.0
# A claim older than this is treated as abandoned (the process died mid-rebuild).
# Deliberately far longer than any plausible reindex: reclaiming too early
# starts a duplicate rebuild, while reclaiming too late only postpones an
# automatic refresh that a manual `novgraph index` can always pre-empt.
_REFRESH_LOCK_TTL = 1800.0
_refresh_lock = threading.Lock()
_refresh_inflight: set[str] = set()
_refresh_last: dict[str, float] = {}


def auto_refresh_enabled() -> bool:
    """Set CODEWIKI_AUTO_REFRESH=0 to keep the index strictly manual."""
    return os.getenv("CODEWIKI_AUTO_REFRESH", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _refresh_in_subprocess() -> bool:
    """Whether to detach the rebuild into its own process.

    Off when frozen — `sys.executable` is then the app itself, so spawning it
    would launch a second copy of the app rather than an indexer, and the frozen
    app is long-lived anyway. CODEWIKI_REFRESH_INPROCESS=1 forces the thread for
    embedders (and for tests that need to patch the indexer).
    """
    if os.getenv("CODEWIKI_REFRESH_INPROCESS", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    try:
        from core.paths import is_frozen
        return not is_frozen()
    except Exception:
        return not bool(getattr(sys, "frozen", False))


def _refreshing_within(key: str, seconds: float) -> bool:
    """Is a refresh CLAIMED for this codebase, by any process, right now?"""
    try:
        con = _db()
        try:
            row = con.execute("SELECT refreshing_at FROM codebases WHERE codebase=?",
                              (key,)).fetchone()
        finally:
            con.close()
        return bool(row and row[0] and (time.time() - float(row[0])) < seconds)
    except Exception:
        return False


def refresh_in_flight(key: str) -> bool:
    """True while a rebuild of `key` is running ANYWHERE.

    Reads the shared claim, not just this process's memory: the rebuild is
    usually happening in a different process entirely, and a banner that says
    'refreshing now' has to be true for the machine, not for the caller.
    """
    with _refresh_lock:
        if key in _refresh_inflight:
            return True
    return _refreshing_within(key, _REFRESH_LOCK_TTL)


def _indexed_within(key: str, seconds: float) -> bool:
    """Did ANY process rebuild this codebase within `seconds`? Cross-process
    debounce built on state that is already shared and already maintained."""
    try:
        con = _db()
        try:
            row = con.execute("SELECT indexed_at FROM codebases WHERE codebase=?",
                              (key,)).fetchone()
        finally:
            con.close()
        return bool(row and row[0] and (time.time() - float(row[0])) < seconds)
    except Exception:
        return False      # unreadable clock must not block the refresh


def _claim_refresh(key: str, ttl: float = _REFRESH_LOCK_TTL) -> bool:
    """Take the refresh claim for `key`, atomically, across processes.

    A conditional UPDATE is the whole lock: SQLite serialises it, so of any
    number of processes racing on the same codebase exactly one sees rowcount 1.
    The same statement reclaims a stale claim left by a process that died.
    """
    try:
        now = time.time()
        con = _db()
        try:
            cur = con.execute(
                "UPDATE codebases SET refreshing_at=? "
                "WHERE codebase=? AND COALESCE(refreshing_at,0) < ?",
                (now, key, now - ttl))
            con.commit()
            return cur.rowcount > 0
        finally:
            con.close()
    except Exception:
        return False


def _release_refresh(key: str) -> None:
    """Drop the claim and the memoised staleness verdict, so the next query
    re-measures against the index we just rebuilt instead of replaying old drift."""
    try:
        con = _db()
        try:
            con.execute("UPDATE codebases SET refreshing_at=0 WHERE codebase=?", (key,))
            con.commit()
        finally:
            con.close()
    except Exception:
        pass
    _staleness_cache.pop(key, None)


def refresh_worker(key: str, root: str) -> None:
    """The rebuild itself. Runs in the detached subprocess (and in the thread
    fallback), so it owns releasing the claim whatever happens — a crash here
    must leave the index stale, never permanently 'refreshing'."""
    try:
        index_codebase(root)
    except Exception:
        pass              # stale beats broken; the banner still tells the truth
    finally:
        _release_refresh(key)


# Runs in a fresh interpreter, so it re-establishes what the parent knew: where
# the code is, and WHICH database to write (tests and NEXUS_HOME both relocate
# it — inheriting the default would rebuild the wrong index).
_REFRESH_BOOTSTRAP = (
    "import sys;"
    "sys.path.insert(0, sys.argv[1]);"
    "from pathlib import Path;"
    "from core import novgraph as cw;"
    "cw._DB_PATH = Path(sys.argv[2]);"
    "cw.refresh_worker(sys.argv[3], sys.argv[4])"
)


def _spawn_refresh(key: str, root: str) -> bool:
    """Start the rebuild in a process that survives this one exiting."""
    try:
        repo_root = str(Path(__file__).resolve().parent.parent)
        cmd = [sys.executable, "-c", _REFRESH_BOOTSTRAP,
               repo_root, str(_db_path()), key, str(root)]
        kwargs: dict = {
            "cwd": repo_root,          # a caller's cwd may vanish; ours will not
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            # DETACHED_PROCESS: no console, no job-object tie to the parent, so
            # the CLI exiting does not take the rebuild with it.
            kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                                       | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        else:
            kwargs["start_new_session"] = True      # survives the parent's exit
        subprocess.Popen(cmd, **kwargs)
        return True
    except Exception:
        return False


def request_refresh(key: str, root: str | Path | None = None,
                    min_interval: float | None = None) -> bool:
    """Rebuild `key`'s structure layer in the background if it has drifted.

    Single-flight and debounced: an agent editing files makes the index stale on
    essentially every query, so an undebounced trigger would reindex forever.
    Returns True when a refresh is in flight (started here or already running).
    Never blocks and never raises — a failed refresh must degrade to a stale
    answer, never to a failed query.
    """
    if not auto_refresh_enabled():
        return False
    # Resolved per call, not bound as a default, so the interval stays tunable
    # (and testable) at runtime.
    interval = _REFRESH_MIN_INTERVAL if min_interval is None else min_interval
    with _refresh_lock:
        if key in _refresh_inflight:
            return True
        if (time.time() - _refresh_last.get(key, 0.0)) < interval:
            return False
    # The in-process guard above is not enough: Claude Code, Codex, the API
    # server and the CLI are SEPARATE processes over one SQLite file, so each
    # would hold its own idea of "recently refreshed" and they would all rebuild
    # at once, fighting for the write lock. `indexed_at` is the shared clock they
    # already agree on — if someone rebuilt this codebase recently, that counts
    # for everyone.
    if _indexed_within(key, interval):
        with _refresh_lock:
            _refresh_last[key] = time.time()
        return False
    # ...and a completed-recently clock cannot see a rebuild still RUNNING, which
    # is the common case here: reindexing takes far longer than the queries that
    # trigger it, so without a claim every query during that window would launch
    # another one.
    if _refreshing_within(key, _REFRESH_LOCK_TTL):
        return True
    if not _claim_refresh(key):
        # Either another process won the race, or this codebase has no row to
        # claim (nothing indexed yet — there is nothing to refresh).
        return _refreshing_within(key, _REFRESH_LOCK_TTL)

    target = root
    if target is None:
        try:
            con = _db()
            try:
                row = con.execute("SELECT root FROM codebases WHERE codebase=?",
                                  (key,)).fetchone()
            finally:
                con.close()
            target = (row[0] if row and row[0] else key)
        except Exception:
            target = key

    with _refresh_lock:
        _refresh_last[key] = time.time()

    if _refresh_in_subprocess() and _spawn_refresh(key, str(target)):
        return True

    # Fallback: this caller outlives the work (server, packaged app), or no
    # subprocess could be started. Track it in-process too, so the claim is not
    # the only thing keeping a second thread from starting.
    with _refresh_lock:
        _refresh_inflight.add(key)

    def _work() -> None:
        try:
            refresh_worker(key, str(target))
        finally:
            with _refresh_lock:
                _refresh_inflight.discard(key)
                _refresh_last[key] = time.time()

    threading.Thread(target=_work, name="codewiki-refresh", daemon=True).start()
    return True


def working_tree(root: str | Path | None = None) -> dict:
    """The UNCOMMITTED development state — what's changed since the last commit,
    straight from git. This is the feed's 'in-progress work' card: committed
    history shows what was checkpointed; this shows what's being built right now.
    Cheap (two git calls), read-only, empty dict when the tree is clean."""
    if root is None:
        _, root = active_codebase()
    root = Path(root).resolve()

    def _git(*args) -> str:
        try:
            r = subprocess.run(["git", "-C", str(root), *args],
                               capture_output=True, text=True, timeout=15,
                               encoding="utf-8", errors="replace")
            return r.stdout if r.returncode == 0 else ""
        except Exception:
            return ""

    # "-- ." scopes both calls to this root and beneath it — a no-op when root
    # is the repo's top level, but load-bearing when it is a subfolder with no
    # .git of its own (git -C still finds the PARENT repo's .git, so unscoped
    # status/diff here silently showed the WHOLE parent repo's uncommitted
    # changes as this subfolder codebase's "in progress" card).
    status = _git("status", "--porcelain", "--", ".")
    if not status.strip():
        return {"dirty": False, "files": 0}
    untracked, changed = [], []
    for line in status.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:].strip().strip('"')
        (untracked if code == "??" else changed).append(path)
    # +/- line counts for tracked modifications (staged + unstaged vs HEAD).
    stats: dict[str, tuple[int, int]] = {}
    ins = dels = 0
    for line in _git("diff", "HEAD", "--numstat", "--", ".").splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            a, d, p = parts
            ai = int(a) if a.isdigit() else 0
            di = int(d) if d.isdigit() else 0
            stats[p.strip().strip('"')] = (ai, di)
            ins += ai
            dels += di
    top = sorted(changed, key=lambda p: -(sum(stats.get(p, (0, 0)))))[:8]
    # Full per-file list (capped) — the dashboard's commit UI needs EVERY file
    # with a checkbox, not just the top-8 summary chips.
    all_files = ([{"path": p, "status": "modified",
                   "insertions": stats.get(p, (0, 0))[0],
                   "deletions": stats.get(p, (0, 0))[1]}
                  for p in sorted(changed)]
                 + [{"path": p, "status": "new", "insertions": 0, "deletions": 0}
                    for p in sorted(untracked)])
    return {
        "dirty": True,
        "files": len(changed) + len(untracked),
        "changed": len(changed), "untracked": len(untracked),
        "insertions": ins, "deletions": dels,
        "top": [{"path": p, "insertions": stats.get(p, (0, 0))[0],
                 "deletions": stats.get(p, (0, 0))[1]} for p in top],
        # Capped for context economy, but the cap is REPORTED: silently dropping
        # files made "what am I working on" lie — the 8 that survive are whichever
        # sort first alphabetically, which on a real change set meant eight
        # boilerplate config files shown and a new module plus four test files
        # hidden. A memory tool that quietly omits the interesting half is worse
        # than one that shows a count.
        "untracked_files": untracked[:8],
        "untracked_shown": min(8, len(untracked)),
        "untracked_truncated": max(0, len(untracked) - 8),
        "all_files": all_files[:200],
        "all_files_truncated": len(all_files) > 200,
    }


# ── why layer ────────────────────────────────────────────────────────────────

def backfill_whys(root: str | Path | None = None, limit: int = 200,
                  since: Optional[str] = None) -> dict:
    """Seed the why-feed from git history so it isn't empty on day one. These
    records are source='git' — the 'why' is the commit subject (real captured
    reasoning starts when Nexus makes commits, see record_why).

    When `since` (a commit sha) is given, ingest ONLY commits in `since..HEAD` —
    the exact new range, with NO count cap — so an incremental sync never drops a
    commit and the timeline stays continuous no matter how many landed at once.
    Without `since`, seed the most-recent `limit` commits (first index)."""
    if root is None:
        _, root = active_codebase()
    given = Path(root).resolve()
    key = _codebase_key(given)
    root = given.parent if given.is_file() else given
    try:
        # Prefix each commit with a record-separator (RS, \x1e) and keep file names
        # newline-separated (--name-only, no -z). -z would NUL-separate the files
        # too, which collapses every commit to a single file — corrupting both the
        # why-feed and the co_change graph that derives from it.
        _range = [f"{since}..HEAD"] if since else [f"-{int(limit)}"]
        raw = subprocess.run(
            # "--", "." scopes to commits touching this root and beneath it.
            # FOUND BY A DASHBOARD BUG: a codebase indexed from a subfolder with
            # no .git of its own (e.g. workspace/engineer inside this very repo)
            # has no separate history — `git -C <subdir>` still finds the
            # PARENT repo's .git (normal git behavior), so an unscoped `log`
            # here silently backfilled the whole parent repo's commits into a
            # subfolder codebase's why-feed. Harmless no-op when root IS the
            # repo's top level: "-- ." there already means "everything".
            ["git", "-C", str(root), "log", *_range,
             "--pretty=format:%x1e%H%x1f%at%x1f%an%x1f%s",
             # -M --name-status, NOT --name-only: a rename has to be VISIBLE
             # here or history stays filed under a path that no longer exists.
             "--name-status", "-M", "--",
             given.name if given.is_file() else "."],
            capture_output=True, text=True, timeout=30,
            # Decode git output as UTF-8 (commit subjects/author names are often
            # non-ASCII — umlauts, CJK, emoji). Without this, Windows falls back to
            # cp1252 and a single non-ASCII byte crashes the entire why-feed +
            # co_change build for that repo. errors='replace' keeps it robust.
            encoding="utf-8", errors="replace")
        if raw.returncode != 0:
            return {"added": 0, "error": (raw.stderr or "git log failed").strip()[:200]}
        out = raw.stdout
    except Exception as exc:
        return {"added": 0, "error": str(exc)[:200]}

    con = _db()
    added = 0
    try:
        # Each record starts with RS (\x1e): a header line (4 fields split by \x1f)
        # followed by the commit's file paths, one per line.
        # Iterate OLDEST-FIRST: git log emits newest-first, and update numbers are
        # assigned in insertion order — numbering the raw stream would make the
        # newest commit #1 and read backwards forever. The `-N` selection still
        # takes the most recent N commits; only the numbering order is flipped.
        # RENAMES ARE FOLLOWED, and it takes two passes. git reports one as
        # `R100<TAB>old<TAB>new`; recording the OLD path filed every pre-rename
        # commit under a name that is no longer on disk, so `why <current path>`
        # answered "no recorded intent" for a file with years of it — and
        # _prune_orphan_edges then deleted its co-change edges for naming a path
        # that does not exist. `canon` maps a historical path to the name the
        # file carries TODAY, and is extended only AFTER the commit that renamed
        # it, so a NEW file created later at the freed-up old path keeps its own
        # history instead of inheriting its predecessor's.
        parsed: list = []
        canon: dict = {}
        for block in out.split("\x1e"):          # git's own order: newest first
            block = block.strip("\n")
            if not block or "\x1f" not in block:
                continue
            header, _, rest = block.partition("\n")
            parts = header.split("\x1f")
            if len(parts) < 4:
                continue
            files, renames = [], []
            for line in rest.splitlines():
                if not line.strip():
                    continue
                cols = [c.strip() for c in line.split("\t")]
                if cols[0].startswith("R") and len(cols) >= 3:
                    renames.append((cols[1], cols[2]))
                    path = cols[2]
                else:
                    path = cols[1] if len(cols) > 1 else cols[0]
                if path:
                    files.append(canon.get(path, path))
            # dict.fromkeys: a commit can touch the same canonical path twice
            # once two historical paths collapse into one.
            parsed.append((parts, list(dict.fromkeys(files))))
            for old_path, new_path in renames:
                canon[old_path] = canon.get(new_path, new_path)

        # OLDEST-FIRST from here: update numbers are assigned in insertion order.
        for parts, files in reversed(parsed):
            sha, ts, author, subject = parts[0], parts[1], parts[2], parts[3]
            try:
                tsf = float(ts)
            except Exception:
                tsf = 0.0
            cur = con.execute(
                "INSERT OR IGNORE INTO whys(codebase,commit_id,ts,author,subject,files,why,source,seq)"
                " VALUES(?,?,?,?,?,?,?, 'git', ?)",
                (key, sha, tsf, author, subject, json.dumps(files), subject,
                 _next_seq(con, key)))
            # Only mirror to FTS (and count) genuinely-new commits — sync re-runs
            # backfill on every HEAD move, so this prevents duplicate FTS rows.
            if cur.rowcount and cur.rowcount > 0:
                con.execute("INSERT INTO why_fts(codebase,commit_id,body) VALUES(?,?,?)",
                            (key, sha, f"{subject} {' '.join(files)}"))
                added += 1
        # CARRY STORED HISTORY ACROSS THE RENAME. The range just read can be a
        # single commit -- an incremental sync right after `git mv` -- while the
        # file's history is already stored under its old name. Rewriting those
        # rows here is what makes a rename cost the user nothing; without it
        # they would have to re-index to get their own history back.
        if canon:
            for cid, files_json in con.execute(
                    "SELECT commit_id, files FROM whys WHERE codebase=?",
                    (key,)).fetchall():
                before = _loads(files_json)
                now = list(dict.fromkeys(canon.get(f, f) for f in before))
                if now != before:
                    con.execute(
                        "UPDATE whys SET files=? WHERE codebase=? AND commit_id=?",
                        (json.dumps(now), key, cid))
        # Co-change coupling and the update→file `changed` edges are both derived
        # from the full why-set, so recompute them whenever history changes
        # (cheap; bounded by commit count).
        _rebuild_cochange(con, key)
        _rebuild_change_edges(con, key)
        # AFTER the rebuild, not before: co-change is recomputed from the whole
        # why-set here, so pruning first would be undone in the same call.
        _prune_orphan_edges(con, key)
        con.commit()
    finally:
        con.close()
    return {"added": added}


def _rebuild_cochange(con: sqlite3.Connection, key: str,
                      max_commit_files: int = 30, min_weight: int = 2,
                      cap: int = 4000) -> int:
    """Derive co_change edges from git history: files that change in the SAME
    commits are coupled, even with no import between them — the relationship static
    analysis can't see. weight = #commits two files co-changed in. Operates on an
    open connection (callers already hold one). Returns #edges written."""
    from itertools import combinations
    pair_count: dict[tuple[str, str], int] = {}
    rows = con.execute("SELECT files FROM whys WHERE codebase=?", (key,)).fetchall()
    for (files_json,) in rows:
        files = _loads(files_json)
        # Code files only, and skip mega-commits (a 200-file commit isn't coupling).
        files = sorted({f for f in files if Path(f).suffix.lower() in _CODE_EXTS})
        if len(files) < 2 or len(files) > max_commit_files:
            continue
        for a, b in combinations(files, 2):
            pair_count[(a, b)] = pair_count.get((a, b), 0) + 1
    con.execute("DELETE FROM edges WHERE codebase=? AND type='co_change'", (key,))
    kept = sorted(((w, a, b) for (a, b), w in pair_count.items() if w >= min_weight),
                  reverse=True)[:cap]
    con.executemany(
        "INSERT OR IGNORE INTO edges(codebase,src,dst,type,weight,source) "
        "VALUES(?,?,?, 'co_change', ?, 'git')",
        [(key, a, b, w) for (w, a, b) in kept])
    return len(kept)


def _prune_orphan_edges(con: sqlite3.Connection, key: str) -> int:
    """Drop edges that name a file which no longer exists.

    HISTORY IS TRUE FOREVER; ADVICE IS NOT. The why-feed correctly remembers a
    deleted file, and edges derived from it inherit that memory — so a file
    deleted months ago kept its co-change partners and kept being offered as
    live coupling. What an agent was told about a path that is not on disk:
    "changed together in 31 commits — historically coupled; editing one often
    requires editing the other". True about the past, and an instruction to go
    edit nothing.

    It reached further than coupling. _file_graph derives its FILE UNIVERSE from
    edge ENDPOINTS rather than from the node table, so one stale edge put a
    deleted file into hubs, layers and subsystems — the computed architecture,
    which is the answer an agent trusts most because it cannot check it by
    reading one file.

    Deliberately NOT pruned:
      • type='changed' — the append-only history tier (update:N -> file). It is
        already kept out of the architecture by the pseudo-node guard, and on
        the real graph its only non-live endpoints are ordinary non-code files
        (.gitignore, workflows) that were never file nodes to begin with.
        Pruning it would delete recorded history to fix a staleness problem it
        does not cause.
      • everything, when the node table is empty. That means "not indexed yet",
        not "every file was deleted" — backfill_whys can run before any index.
        Without this guard the first sync on a fresh clone would wipe the whole
        edge set. Degrade, never fail.

    Self-healing: co-change is recomputed from the why-set on every history
    change, so a file that comes back (a revert, a branch switch) gets its edges
    back on the next sync. This removes a claim, never a fact.
    """
    live = {r[0] for r in con.execute(
        "SELECT path FROM nodes WHERE codebase=? AND kind='file'", (key,))}
    if not live:
        return 0

    # SYMBOLS TOO, not just files. Checking only the part before '#' left the
    # same bug one level down: a symbol deleted from a file that SURVIVES kept
    # every edge pointing at it. Static edges are rebuilt each index so they
    # self-correct, but the LLM-inferred ontology deliberately survives a
    # reindex in order to grow — so those accumulate for as long as the install
    # lives. This repo's own graph carried one: `api_server.py#_bridge_chat_stream
    # orchestrates nexus/agent.py#Nexus`, naming a function that no longer exists.
    #
    # `with_syms` is the guard: judge a symbol endpoint ONLY for files whose
    # symbols were actually extracted. A file the parser could not read has zero
    # symbol nodes, which means "not known", not "no symbols" — without this,
    # every symbol edge into an unparsed language would be deleted as stale.
    syms: set[str] = set()
    with_syms: set[str] = set()
    for p, n in con.execute(
            "SELECT path, name FROM nodes WHERE codebase=? AND name!=''", (key,)):
        syms.add(f"{p}#{n}")
        with_syms.add(p)

    dead = []
    for rowid, src, dst in con.execute(
            "SELECT rowid, src, dst FROM edges WHERE codebase=? AND type!='changed'", (key,)):
        for end in (src, dst):
            f = end.split("#")[0]
            if not f or is_pseudo_node(f):
                continue
            if f not in live:
                dead.append((rowid,))
                break
            if "#" in end and f in with_syms and end not in syms:
                dead.append((rowid,))
                break
    if dead:
        con.executemany("DELETE FROM edges WHERE rowid=?", dead)
    return len(dead)


def _rebuild_change_edges(con: sqlite3.Connection, key: str,
                          max_updates: int = 500, max_files: int = 40) -> int:
    """Put HISTORY INTO THE GRAPH: each update becomes a node (`update:<seq>`)
    with `changed` edges to the files it touched.

    This is what makes the knowledge graph a memory rather than a snapshot — an
    agent asking about a file now learns which changes touched it and WHY, from
    the same graph query that tells it who imports the file. Update nodes are
    deliberately NOT written to the `nodes` table: that table drives file/symbol
    search and the architecture consensus, and history has no business skewing
    either. They are synthesised in _node_meta instead.

    Bounded on purpose (most recent N updates, M files each) so a long history
    can't explode the edge table."""
    rows = con.execute(
        "SELECT seq, files, why, subject FROM whys WHERE codebase=? AND seq>0 "
        "ORDER BY seq DESC LIMIT ?", (key, max_updates)).fetchall()
    con.execute("DELETE FROM edges WHERE codebase=? AND type='changed'", (key,))
    payload = []
    for seq, files_json, why, subject in rows:
        label = (why or subject or "").strip().replace("\n", " ")[:160]
        for f in _loads(files_json)[:max_files]:
            if not f:
                continue
            payload.append((key, f"update:{seq}", f, 1, "git",
                            f"update #{seq} changed `{f}` — {label}" if label
                            else f"update #{seq} changed `{f}`"))
    con.executemany(
        "INSERT OR IGNORE INTO edges(codebase,src,dst,type,weight,source,description) "
        "VALUES(?,?,?, 'changed', ?,?,?)", payload)
    return len(payload)


# Where a why came from, ordered by how much it should be trusted. A row may be
# rewritten by its own rank or better, never by a weaker one.
#
#   git      the backfill: a commit subject and nothing else
#   session  DERIVED from what an agent actually did — the task it was given and
#            the memory it consulted. Evidence, not authorship.
#   nexus    an agent or a human WROTE the reasoning down
#
# The rule exists because automatic capture runs on every session close. Without
# it, a machine-derived row would silently overwrite reasoning someone took the
# trouble to write, and the better the automation got the more of it would be
# destroyed.
_WHY_SOURCE_RANK = {"git": 0, "session": 1, "nexus": 2}


def record_why(commit_id: str, intent: str = "", reasoning: str = "", why: str = "",
               files: Optional[list] = None, affects: Optional[list] = None,
               subject: str = "", root: str | Path | None = None,
               source: str = "nexus", author: str = "nexus") -> bool:
    """Capture the reasoning behind a change. Returns True if the row was written.

    `source` declares WHERE the reasoning came from, and a weaker source can
    never overwrite a stronger one (see _WHY_SOURCE_RANK). The default stays
    'nexus' so every existing caller — the CLI, the MCP tool, the dashboard
    commit box — keeps writing authored reasoning exactly as before.
    """
    if root is None:
        _, root = active_codebase()
    key = _codebase_key(Path(root).resolve())
    con = _db()
    try:
        # This REPLACEs a row the git backfill usually created already (the common
        # case: an agent recording reasoning for a commit codewiki has seen), so
        # carry over everything the caller didn't supply instead of blanking it:
        #   • seq   — a number shown to a human must never change meaning
        #   • files — the file list drives the `changed` history edges AND the
        #             co-change graph; recording a why must never make the system
        #             forget what the commit touched
        prior = con.execute(
            "SELECT seq, files, affects, source FROM whys WHERE codebase=? AND commit_id=?",
            (key, commit_id)).fetchone()
        # Never downgrade. Equal rank still writes, so an agent re-recording its
        # own reasoning updates it.
        if prior and (_WHY_SOURCE_RANK.get(source, 0)
                      < _WHY_SOURCE_RANK.get(prior[3] or "git", 0)):
            return False
        seq = int(prior[0]) if prior and prior[0] else _next_seq(con, key)
        if not files and prior and prior[1]:
            files = _loads(prior[1])
        if not affects and prior and prior[2]:
            affects = _loads(prior[2])
        con.execute(
            "INSERT OR REPLACE INTO whys(codebase,commit_id,ts,author,subject,files,"
            "intent,reasoning,why,affects,source,seq) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, commit_id, time.time(), author, subject,
             json.dumps(files or []), intent, reasoning,
             why or subject or intent, json.dumps(affects or []), source, seq))
        # Replace (not append) the FTS row so re-recording a commit can't dupe it.
        con.execute("DELETE FROM why_fts WHERE codebase=? AND commit_id=?", (key, commit_id))
        con.execute("INSERT INTO why_fts(codebase,commit_id,body) VALUES(?,?,?)",
                    (key, commit_id, f"{subject} {intent} {reasoning} {why}"))
        con.commit()
        return True
    finally:
        con.close()


def compute_affects(files, codebase: Optional[str] = None, limit: int = 40) -> list:
    """Blast radius of a change: the files that structurally DEPEND ON the given
    changed files (incoming imports/calls/inherits) plus git co-change coupling —
    i.e. 'what this change can break'. Deterministic, read straight from the graph,
    so a why-record becomes actionable impact info, not just a description."""
    changed = {f for f in (files or []) if f}
    if not changed:
        return []
    key, _ = _resolve_codebase(codebase)
    affected: set[str] = set()
    con = _db()
    try:
        for f in changed:
            rows = con.execute(
                "SELECT src,dst,type FROM edges WHERE codebase=? AND type!='contains' "
                "AND (dst=? OR dst LIKE ? OR src=? OR src LIKE ?)",
                (key, f, f + "#%", f, f + "#%")).fetchall()
            for src, dst, typ in rows:
                f_is_dst = (dst == f or dst.startswith(f + "#"))
                f_is_src = (src == f or src.startswith(f + "#"))
                if typ == "co_change":
                    other = dst if f_is_src else src          # symmetric coupling
                elif f_is_dst:
                    other = src                                # src depends on f → impacted
                else:
                    continue                                   # f depends on dst → not impacted
                of = other.split("#")[0]
                # A `changed` edge points from the COMMIT that touched this file,
                # so its other end is history, not a dependant. Listing it under
                # "depends on these files" named commits as if they were code.
                if of and of not in changed and not is_pseudo_node(of):
                    affected.add(of)
    finally:
        con.close()
    return sorted(affected)[:limit]


def get_update(ref: str, codebase: Optional[str] = None,
               max_diff_bytes: int = 120_000) -> dict:
    """FULL ACCOUNTABILITY for one update: everything the system knows about a
    single change, assembled from all three layers.

      • the record  — number, sha, author, date, and the captured why/intent/
                      reasoning (what git cannot store)
      • the change  — per-file +/- counts and the actual diff, straight from git
      • the impact  — blast radius from the graph (what depends on these files)
      • the context — the neighbouring updates, and the other changes that
                      touched the same files (this file's history)

    `ref` is an update number ('#42'), a full/short sha, or a subject fragment.
    The diff is capped: a huge commit must not hang the panel.
    """
    key, root = _resolve_codebase(codebase)
    con = _db()
    try:
        row = None
        n = parse_update_ref(ref)
        cols = ("commit_id,ts,author,subject,files,intent,reasoning,why,source,affects,seq")
        if n is not None:
            row = con.execute(f"SELECT {cols} FROM whys WHERE codebase=? AND seq=?",
                              (key, n)).fetchone()
        if row is None:
            r = str(ref or "").strip()
            row = con.execute(
                f"SELECT {cols} FROM whys WHERE codebase=? AND commit_id LIKE ?",
                (key, r + "%")).fetchone()
        if row is None:
            # GIT REFS ARE NOT TEXT. 'HEAD' — record_why's own documented
            # default — a branch, a tag, or 'HEAD~2' must resolve to the
            # commit they actually name, not fall into the subject-fragment
            # search below, where a commit that merely CONTAINS the word
            # "HEAD" in its subject wins by accident. Confirmed live: ref=
            # 'HEAD' returned an unrelated commit whose subject started "The
            # SDK finds its own HEAD...". Resolve via git first; only a ref
            # git itself cannot place falls through to the text guess.
            sha = _git_resolve_ref(root, ref)
            if sha:
                row = con.execute(
                    f"SELECT {cols} FROM whys WHERE codebase=? AND commit_id LIKE ?",
                    (key, sha + "%")).fetchone()
        if row is None:
            hits = search_why(str(ref), codebase=key, limit=1)
            if hits:
                row = con.execute(
                    f"SELECT {cols} FROM whys WHERE codebase=? AND commit_id LIKE ?",
                    (key, hits[0]["commit"] + "%")).fetchone()
        if row is None:
            return {"found": False, "ref": ref}

        rec = _why_row(row)
        full_sha = row[0]
        seq = rec.get("seq") or 0

        # Neighbouring updates — lets the UI walk the timeline one step at a time.
        prev_r = con.execute("SELECT MAX(seq) FROM whys WHERE codebase=? AND seq<?",
                             (key, seq)).fetchone() if seq else None
        next_r = con.execute("SELECT MIN(seq) FROM whys WHERE codebase=? AND seq>?",
                             (key, seq)).fetchone() if seq else None

        # Other updates that touched the same files = this change's lineage.
        related: list[dict] = []
        for f in (rec.get("files") or [])[:6]:
            for cid, s, subj, ts in con.execute(
                    "SELECT commit_id,seq,subject,ts FROM whys WHERE codebase=? "
                    "AND commit_id!=? AND files LIKE ? ORDER BY ts DESC LIMIT 4",
                    (key, full_sha, f'%"{f}"%')).fetchall():
                if not any(r0["commit"] == cid[:10] for r0 in related):
                    related.append({"commit": cid[:10], "seq": s, "subject": subj,
                                    "ts": ts, "file": f})
        related = sorted(related, key=lambda r0: -(r0["ts"] or 0))[:8]
    finally:
        con.close()

    # ── git: the actual change (stats + diff), read-only ────────────────────
    stats: list[dict] = []
    diff, truncated = "", False
    if root and Path(root).is_dir():
        def _git(*args) -> str:
            try:
                r = subprocess.run(["git", "-C", str(root), *args],
                                   capture_output=True, text=True, timeout=25,
                                   encoding="utf-8", errors="replace")
                return r.stdout if r.returncode == 0 else ""
            except Exception:
                return ""
        for line in _git("show", "--numstat", "--format=", full_sha).splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                a, d, p = parts
                stats.append({"path": p.strip().strip('"'),
                              "insertions": int(a) if a.isdigit() else 0,
                              "deletions": int(d) if d.isdigit() else 0,
                              "binary": not (a.isdigit() and d.isdigit())})
        diff = _git("show", "--format=", "--patch", full_sha)
        if len(diff) > max_diff_bytes:
            diff, truncated = diff[:max_diff_bytes], True

    return {
        "found": True, "codebase": key, **rec, "sha": full_sha,
        "stats": stats,
        "insertions": sum(s["insertions"] for s in stats),
        "deletions": sum(s["deletions"] for s in stats),
        "diff": diff, "diff_truncated": truncated,
        "prev_seq": (prev_r[0] if prev_r and prev_r[0] else None),
        "next_seq": (next_r[0] if next_r and next_r[0] else None),
        "related": related,
    }


# ── queries (for the tools + the dashboard panel) ────────────────────────────

def _fts_query(q: str) -> str:
    """Turn free text into a safe FTS5 MATCH (OR of prefix terms)."""
    terms = [t for t in "".join(c if c.isalnum() or c.isspace() else " " for c in q).split() if t]
    return " OR ".join(f"{t}*" for t in terms[:12]) or '""'


# A negative or zero LIMIT means "no limit" to SQLite, not "give me nothing" —
# a caller passing limit=-1 or limit=0 got every row in the table instead of
# being refused or clamped. The upper bound is new too: limit=999999 returned
# the entire matching set, the opposite of the "pull small, never dump the
# whole graph" budget this engine is otherwise built around. Mirrors
# SEARCH_MAX_LIMIT in gateway/hosted_store.py — same bug, independently
# reachable on this side since core/novgraph.py never imports gateway/.
SEARCH_MAX_LIMIT = 50


def _clamp_limit(limit: int) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 12
    return max(1, min(n, SEARCH_MAX_LIMIT))


def _escape_like(s: str) -> str:
    """Escape SQL LIKE metacharacters so a literal '%' or '_' in a search
    query matches itself rather than "any sequence"/"any single character".
    Only reachable when FTS5 itself is unavailable and this function falls
    back to LIKE — but a query containing '%' still deserves a correct
    answer on a machine without FTS5, not a silently wrong one."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_structure(query: str, codebase: Optional[str] = None, limit: int = 12) -> list[dict]:
    key, _ = _resolve_codebase(codebase)
    limit = _clamp_limit(limit)
    con = _db()
    try:
        # EXACT NAME FIRST — a fact, not a phrase. Mirrors search_why's
        # exact-touch-before-thematic ordering (below in this file) for the
        # identical reason: a query that IS a symbol or file name (e.g.
        # "agent_connectors") is naming ONE specific thing. _fts_query treats
        # an underscore as a word break ("agent_connectors" -> "agent* OR
        # connectors*"), so a dozen loosely related Connector* symbols
        # elsewhere in the codebase outranked the one row that IS the answer
        # — a file-kind node's `name` column is always '' (only symbols carry
        # one), so no amount of FTS column weighting could fix this alone.
        # A literal name/basename match is placed first, unconditionally.
        exact = []
        stripped = query.strip()
        if stripped:
            exact = con.execute(
                "SELECT kind,path,name,signature,summary,lineno,logic FROM nodes "
                "WHERE codebase=? AND ("
                "  (kind != 'file' AND LOWER(name) = LOWER(?))"
                "  OR (kind = 'file' AND ("
                "    LOWER(path) LIKE '%/' || LOWER(?) || '.%' ESCAPE '\\'"
                "    OR LOWER(path) LIKE LOWER(?) || '.%' ESCAPE '\\'"
                "  ))"
                ") LIMIT ?",
                (key, stripped, _escape_like(stripped), _escape_like(stripped), limit)
            ).fetchall()
        try:
            rows = con.execute(
                "SELECT n.kind,n.path,n.name,n.signature,n.summary,n.lineno,n.logic FROM node_fts f "
                "JOIN nodes n ON n.codebase=f.codebase AND n.kind=f.kind AND n.path=f.path AND n.name=f.name "
                "WHERE f.codebase=? AND node_fts MATCH ? ORDER BY rank LIMIT ?",
                (key, _fts_query(query), limit)).fetchall()
        except Exception:
            like = f"%{_escape_like(query)}%"
            rows = con.execute(
                "SELECT kind,path,name,signature,summary,lineno,logic FROM nodes "
                "WHERE codebase=? AND (name LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\') LIMIT ?",
                (key, like, like, like, limit)).fetchall()
    finally:
        con.close()
    seen = {(r[0], r[1], r[2]) for r in exact}
    rows = (exact + [r for r in rows if (r[0], r[1], r[2]) not in seen])[:limit]
    hits = [{"kind": r[0], "path": r[1], "name": r[2], "signature": r[3],
             "summary": r[4], "lineno": r[5], "logic": _loads(r[6])} for r in rows]
    # LIVENESS ON SEARCH. Text relevance cannot tell a live symbol from one
    # nobody has touched since the first commit, so an agent looking for "how do
    # we do X here" is as likely to be shown the abandoned way as the current
    # one — and it will then copy it. Ordering is STABLE, so relevance still
    # decides among equally-live hits; liveness only breaks the tie the text
    # score cannot.
    try:
        dead = liveness(codebase).get("vestigial_set") or set()
    except Exception:
        dead = set()
    if dead:
        for h in hits:
            h["vestigial"] = h["path"] in dead
        hits.sort(key=lambda h: 1 if h.get("vestigial") else 0)
    return hits


def _apply_precision(rows: list[dict], precision: str) -> list[dict]:
    """`precision='precise'` keeps only entries an agent recorded real intent
    for — the exact `WhyEntry.reasoned` condition (gateway/novgraph_port.py),
    reused rather than re-derived so the two surfaces mean the same thing by
    the same test. A hub file's touches are mostly `source='git'` backfill
    (the `why` is just the commit subject); this is the lever for "skip the
    volume, show me what was actually explained." No-op for medium/general."""
    if precision != "precise":
        return rows
    return [r for r in rows if r.get("source") != "git" and (r.get("why") or r.get("intent"))]


def search_why(target: str, codebase: Optional[str] = None, limit: int = 8,
               precision: str = "medium") -> list[dict]:
    """`precision`: 'medium' (default, today's behaviour, unchanged) | 'precise'
    (only entries with substantively recorded reasoning — see _apply_precision)
    | 'general' (a wider net). Any other value degrades to 'medium' rather than
    raising. 'precise' fetches a WIDER raw window before filtering (reasoned
    entries can be sparse among a hub file's touches — filtering after a
    naively small DB LIMIT could silently under-return), then truncates to a
    small effective limit; 'general' simply raises both."""
    if precision not in ("precise", "general"):
        precision = "medium"
    fetch_limit = {"precise": max(limit * 5, 20), "general": max(limit, 20)}.get(precision, limit)
    eff_limit = {"precise": min(limit, 4), "general": max(limit, 20)}.get(precision, limit)
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        # A bare update number ('#42', 'update 42') is an EXACT lookup, not a text
        # search — that's the whole point of having our own serial: you can name
        # one change and get exactly it.
        n = parse_update_ref(target)
        if n is not None:
            rows = con.execute(
                "SELECT commit_id,ts,author,subject,files,intent,reasoning,why,source,affects,seq "
                "FROM whys WHERE codebase=? AND seq=?", (key, n)).fetchall()
            if rows:
                return _apply_precision([_why_row(r) for r in rows], precision)[:eff_limit]
        # A FILE PATH is a fact, not a phrase. "why core/integrations.py" must
        # answer with commits that ACTUALLY TOUCHED that file, or say plainly
        # that none did — never blend in commits that merely SAY a matching
        # word, displayed with nothing to mark them as unconfirmed. That used
        # to happen (a commit titled "integration wiring" that never touched
        # the file) and, worse, was the ONLY thing returned when nothing had
        # ever touched the path at all — a confidently wrong answer for a
        # target that doesn't exist. No info is better than stale info: for a
        # path target, thematic full-text is not consulted at all, so there is
        # nothing left to silently pad the answer with.
        if _looks_like_path(target):
            base = target.rsplit("/", 1)[-1]
            touched = con.execute(
                "SELECT commit_id,ts,author,subject,files,intent,reasoning,why,source,affects,seq "
                "FROM whys WHERE codebase=? AND (files LIKE ? OR files LIKE ?) "
                "ORDER BY ts DESC, seq DESC LIMIT ?",
                (key, f'%"{target}"%', f'%/{base}"%', fetch_limit)).fetchall()
            return _apply_precision([_why_row(r) for r in touched], precision)[:eff_limit]
        try:
            rows = con.execute(
                "SELECT w.commit_id,w.ts,w.author,w.subject,w.files,w.intent,w.reasoning,w.why,w.source,w.affects,w.seq "
                "FROM why_fts f JOIN whys w ON w.codebase=f.codebase AND w.commit_id=f.commit_id "
                "WHERE f.codebase=? AND why_fts MATCH ? ORDER BY rank LIMIT ?",
                (key, _fts_query(target), fetch_limit)).fetchall()
        except Exception:
            like = f"%{target}%"
            rows = con.execute(
                "SELECT commit_id,ts,author,subject,files,intent,reasoning,why,source,affects,seq FROM whys "
                "WHERE codebase=? AND (subject LIKE ? OR why LIKE ? OR reasoning LIKE ? OR files LIKE ?) "
                "ORDER BY ts DESC LIMIT ?",
                (key, like, like, like, like, fetch_limit)).fetchall()
    finally:
        con.close()
    return _apply_precision([_why_row(r) for r in rows], precision)[:eff_limit]


def _looks_like_path(target: str) -> bool:
    """A path, not a topic — worth asking the `files` column about first."""
    t = (target or "").strip()
    return bool(t) and ("/" in t or "\\" in t
                        or "." in t.rsplit("/", 1)[-1][1:])


def _why_row(r) -> dict:
    return {"commit": r[0][:10], "ts": r[1], "author": r[2], "subject": r[3],
            "files": _loads(r[4]), "intent": r[5], "reasoning": r[6],
            "why": r[7], "source": r[8],
            "affects": _loads(r[9]) if len(r) > 9 else [],
            # Nexus's own update number for this commit — stable, per codebase,
            # human-referenceable ("#42") where the SHA is opaque and unordered.
            "seq": (r[10] if len(r) > 10 and r[10] else 0)}


def _loads(s):
    try:
        return json.loads(s) if s else []
    except Exception:
        return []


def get_map(codebase: Optional[str] = None) -> dict:
    """Structure for the dashboard panel: files (with their symbols)."""
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        rows = con.execute(
            "SELECT kind,path,name,signature,summary,lineno,logic FROM nodes WHERE codebase=? "
            "ORDER BY path, lineno", (key,)).fetchall()
        meta = con.execute(
            "SELECT display,n_files,n_symbols,indexed_at FROM codebases WHERE codebase=?",
            (key,)).fetchone()
    finally:
        con.close()
    files: dict[str, dict] = {}
    for kind, path, name, sig, summ, lineno, logic in rows:
        f = files.setdefault(path, {"path": path, "summary": "", "symbols": []})
        if kind == "file":
            f["summary"] = summ
        else:
            f["symbols"].append({"kind": kind, "name": name, "signature": sig,
                                 "summary": summ, "lineno": lineno, "logic": _loads(logic)})
    return {"codebase": key, "display": (meta[0] if meta else Path(key).name),
            "n_files": (meta[1] if meta else len(files)),
            "n_symbols": (meta[2] if meta else 0),
            "indexed_at": (meta[3] if meta else 0),
            "files": sorted(files.values(), key=lambda x: x["path"])}


def get_why_feed(codebase: Optional[str] = None, limit: int = 50) -> list[dict]:
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        rows = con.execute(
            "SELECT commit_id,ts,author,subject,files,intent,reasoning,why,source,affects,seq FROM whys "
            "WHERE codebase=? ORDER BY ts DESC LIMIT ?", (key, limit)).fetchall()
    finally:
        con.close()
    return [_why_row(r) for r in rows]


def forget_codebase(key: str) -> dict:
    """Remove ONE codebase and everything derived from it. Returns what went.

    THE GRAPH IS THE ONLY THING TOUCHED. No file on disk is read, moved or
    deleted — a codebase entry is memory ABOUT a directory, and dropping the
    memory must never be a way to lose the code. That is principle 13 ("Know,
    don't do"): infrastructure that acts inherits every consequence.

    EVERY table carrying a `codebase` column, derived from the schema rather
    than from a hand-written list. core/repos.remove_repo has such a list and it
    is already incomplete — it misses `summaries` and `file_extract`, so a
    removed repo left rows behind that nothing would ever clean up. A list that
    has to be updated whenever a table is added is a list that will be wrong
    again; asking the database what it holds cannot drift.
    """
    key = (key or "").strip()
    if not key:
        return {"ok": False, "error": "name the codebase"}
    con = _db()
    try:
        before = con.execute("SELECT COUNT(*) FROM nodes WHERE codebase=?", (key,)).fetchone()[0]
        known = con.execute("SELECT 1 FROM codebases WHERE codebase=?", (key,)).fetchone()
        if not known and not before:
            return {"ok": False, "error": f"not indexed: {key}"}
        removed: dict[str, int] = {}
        for (tbl,) in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({tbl})")]
            if "codebase" not in cols:
                continue
            try:
                cur = con.execute(f"DELETE FROM {tbl} WHERE codebase=?", (key,))
                if cur.rowcount > 0:
                    removed[tbl] = cur.rowcount
            except Exception:
                # An FTS shadow table can refuse a direct delete; the content
                # table's own delete already removed what it mirrors, so this
                # is not a failure worth aborting the whole purge over.
                pass
        con.commit()
        out = {"ok": True, "codebase": key, "nodes": before, "tables": removed}
        _dashboard_ping("codebases", codebase=key)
        return out
    finally:
        con.close()


def list_codebases() -> list[dict]:
    con = _db()
    try:
        rows = con.execute(
            "SELECT codebase,display,n_files,n_symbols,indexed_at FROM codebases "
            "ORDER BY indexed_at DESC").fetchall()
    finally:
        con.close()
    return [{"codebase": r[0], "display": r[1], "n_files": r[2],
             "n_symbols": r[3], "indexed_at": r[4]} for r in rows]


def sync_all_codebases() -> dict:
    """Keep EVERY indexed codebase in lockstep with git — not just the active one
    the dashboard is polling. Each sync is a near-zero no-op when that repo's HEAD
    hasn't moved, so this is cheap to run on the idle reflection pass. It makes
    'any change is shown in codewiki' true for ALL codebases (added GitHub repos,
    other workspaces), continuously, even when they aren't being viewed. The
    codebase key IS the repo's absolute root, so no path lookup is needed."""
    out = {"checked": 0, "changed": 0, "new_whys": 0, "repos": []}
    for cb in list_codebases():
        key = cb["codebase"]
        root = Path(key)
        if not (root / ".git").is_dir():       # only git-backed codebases can sync
            continue
        out["checked"] += 1
        try:
            rep = sync_codebase(root)
        except Exception:
            continue
        if rep.get("changed"):
            out["changed"] += 1
            out["new_whys"] += rep.get("new_whys", 0)
            out["repos"].append({"codebase": key, "display": cb.get("display", ""),
                                 "new_whys": rep.get("new_whys", 0)})
    return out


# ── ontology / knowledge graph ───────────────────────────────────────────────

# Direction labels for KNOWN syntactic relations. The vocabulary is open: any type
# not listed here (e.g. an LLM-inferred 'validates') still works — it just falls
# back to `type` outgoing and `type_by` incoming. Nothing about the graph requires
# a relation to be pre-declared in code.
_REL_REVERSE = {"imports": "imported_by", "imports_symbol": "imported_by",
                "calls": "called_by", "instantiates": "instantiated_by",
                "inherits": "inherited_by", "contains": "contained_by",
                "overrides": "overridden_by",
                # operational + cross-language relations (B/C)
                "reads_env": "read_by", "exposes": "exposed_by",
                "calls_endpoint": "served_by", "tests": "tested_by"}
_REL_OUT_FOLD = {"imports_symbol": "imports"}     # symbol-imports display under imports
_REL_SYMMETRIC = {"co_change"}                    # undirected — same label both ways


def _rel_out_label(t: str) -> str:
    return t if t in _REL_SYMMETRIC else _REL_OUT_FOLD.get(t, t)


def _rel_in_label(t: str) -> str:
    return t if t in _REL_SYMMETRIC else _REL_REVERSE.get(t, f"{t}_by")


def get_ontology(codebase: Optional[str] = None) -> dict:
    """The DISCOVERED schema of a codebase — what node kinds and relation types
    actually exist, with counts and provenance. Built from the data, never from a
    hardcoded list, so the UI legend / API describe whatever the ontology has grown
    to include (syntactic + git + LLM-inferred)."""
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        kinds = con.execute(
            "SELECT kind, count(*) FROM nodes WHERE codebase=? GROUP BY kind ORDER BY 2 DESC",
            (key,)).fetchall()
        rels = con.execute(
            "SELECT type, source, count(*) FROM edges WHERE codebase=? "
            "GROUP BY type, source ORDER BY 3 DESC", (key,)).fetchall()
    finally:
        con.close()
    return {
        "codebase": key,
        "node_kinds": [{"kind": k, "count": c} for k, c in kinds],
        "relations": [{"type": t, "source": s, "count": c} for t, s, c in rels],
    }


def _node_meta(con: sqlite3.Connection, key: str, ids) -> dict[str, dict]:
    """Decorate node ids with their kind/summary/signature for the graph + panel."""
    out: dict[str, dict] = {}
    for nid in ids:
        if nid.startswith("update:"):
            # History nodes are synthesised, never stored in `nodes` — so they
            # render in the graph without polluting symbol search or consensus.
            n = nid.split(":", 1)[1]
            row = con.execute(
                "SELECT why, subject, ts, source FROM whys WHERE codebase=? AND seq=?",
                (key, int(n) if n.isdigit() else -1)).fetchone()
            out[nid] = {"id": nid, "kind": "update", "path": "", "name": f"#{n}",
                        "signature": f"update #{n}",
                        "summary": ((row[0] or row[1]) if row else "")[:200],
                        "lineno": 0, "ts": (row[2] if row else 0),
                        "source": (row[3] if row else "")}
        elif "#" in nid:
            path, name = nid.split("#", 1)
            row = con.execute(
                "SELECT kind,signature,summary,lineno,logic FROM nodes "
                "WHERE codebase=? AND path=? AND name=?", (key, path, name)).fetchone()
            out[nid] = {"id": nid, "kind": (row[0] if row else "symbol"), "path": path,
                        "name": name, "signature": (row[1] if row else ""),
                        "summary": (row[2] if row else ""), "lineno": (row[3] if row else 0),
                        "logic": _loads(row[4]) if row else {}}
        else:
            # name='' covers both file nodes AND operational resource nodes
            # (env:/route:), so resource nodes resolve + render in the graph too.
            row = con.execute(
                "SELECT kind,summary FROM nodes WHERE codebase=? AND path=? AND name='' LIMIT 1",
                (key, nid)).fetchone()
            out[nid] = {"id": nid, "kind": (row[0] if row else "file"), "path": nid, "name": "",
                        "signature": "", "summary": (row[1] if row else ""), "lineno": 0}
    return out


def _disp(meta: dict) -> str:
    """Short display name for a node from its meta."""
    if not meta:
        return "?"
    return meta.get("name") or (meta.get("path", "").split("/")[-1]) or meta.get("id", "?")


def _edge_detail(etype: str, src: dict, dst: dict, weight: int,
                 source: str, stored: str = "") -> str:
    """A fundamental, human description of HOW two nodes relate and the EFFECT of
    that relation. Deterministic templates for the syntactic backbone (enriched with
    the target's own summary so it reads as 'what it does'); the LLM's own rationale
    for inferred edges. This is the sentence shown on an edge in the graph."""
    s, d = _disp(src), _disp(dst)
    dsum = (dst.get("summary") or "").strip().rstrip(".")
    # Only use the target's summary as the "effect" when it's a real symbol — a file
    # node's summary is just 'py · N lines', which adds noise, not meaning.
    effect = f" {d}: {dsum}." if dsum and dst.get("name") else ""
    if source == "inferred" and stored:
        return stored
    t = {
        "calls": f"`{s}` calls `{d}`, so its behaviour depends on what `{d}` does.{effect} "
                 f"Changing `{d}`'s contract can break `{s}`.",
        "instantiates": f"`{s}` creates `{d}` objects — it depends on `{d}`'s shape and constructor.{effect}",
        "imports": f"`{s}` imports `{d}` — a module-level dependency; `{d}` must exist and keep its interface.",
        "imports_symbol": f"`{s}` imports the symbol `{d}` directly and uses it.{effect}",
        "inherits": f"`{s}` inherits from `{d}`: it gains `{d}`'s methods and may override them, "
                    f"so changes to `{d}` propagate into `{s}`.{effect}",
        "overrides": f"`{s}` overrides `{d}` — instances of the subclass dispatch to `{s}` "
                     f"instead; changing `{d}`'s contract or callers' expectations affects both.{effect}",
        "contains": f"`{d}` is defined inside `{s}` — part of its structure.{effect}",
        "co_change": f"`{s}` and `{d}` changed together in {weight} commit(s) — historically coupled; "
                     f"editing one often requires editing the other (a dependency git reveals that the "
                     f"code structure does not).",
    }.get(etype)
    if t:
        return t
    # History edges carry their own sentence (the recorded why), which is far
    # more informative than any template could be.
    if etype == "changed" and stored:
        return stored
    # Emergent / inferred type without a stored sentence.
    return f"`{s}` {etype.replace('_', ' ')} `{d}`.{effect}"


def _resolve_node(con: sqlite3.Connection, key: str, target: str) -> Optional[str]:
    """Map a user-supplied file path / symbol name / node id to a real node id."""
    t = (target or "").strip().replace("\\", "/")
    if not t:
        return None
    # An update reference ('#42' / 'update:42') resolves to its history node, so
    # the graph can be centred on a CHANGE, not just on code.
    if t.startswith("update:") and t.split(":", 1)[1].isdigit():
        return t
    n = parse_update_ref(t)
    if n is not None and con.execute(
            "SELECT 1 FROM whys WHERE codebase=? AND seq=?", (key, n)).fetchone():
        return f"update:{n}"
    if "#" in t:
        return t
    # Exact path of a file OR a resource node (env:VAR / route:/p), both name=''.
    if con.execute("SELECT 1 FROM nodes WHERE codebase=? AND path=? AND name=''",
                   (key, t)).fetchone():
        return t
    r = con.execute("SELECT path,name FROM nodes WHERE codebase=? AND name=? LIMIT 1",
                    (key, t)).fetchone()
    if r:
        return f"{r[0]}#{r[1]}"
    r = con.execute("SELECT path FROM nodes WHERE codebase=? AND kind='file' AND path LIKE ? LIMIT 1",
                    (key, f"%{t}%")).fetchone()
    if r:
        return r[0]
    r = con.execute("SELECT path,name FROM nodes WHERE codebase=? AND kind!='file' AND name LIKE ? LIMIT 1",
                    (key, f"%{t}%")).fetchone()
    if r:
        return f"{r[0]}#{r[1]}"
    return None


# ── impact: what a change can reach, separated by KIND of evidence ───────────
# Impact analysis must not PREDICT. "Changing X will break Y" is falsifiable, is
# sometimes wrong, and one wrong call teaches an agent to ignore the tool
# forever — the way nobody reads a linter that cries wolf. So this reports
# facts and leaves the meaning to the reader, which is the same discipline the
# summary's `unattested` check already follows.
#
# Three tiers, because they carry genuinely different certainty:
#
#   DIRECT      "4 files import this symbol" — not a prediction at all. A fact
#               about the code as it stands. Change the signature and they break.
#   COUPLED     "changed together in 7 of 9 commits, with no import between
#               them" — a fact about HISTORY, carrying its own strength. This is
#               the tier no competitor can derive from source, and the tier that
#               is probabilistic. It says so.
#   ISOLATED    "nothing depends on this, and nothing has touched it" — also a
#               fact, and often the most actionable one: safe to change.
#
# Structural edges only. `contains` is hierarchy, not dependency, and `changed`
# points at a COMMIT — listing it named history as if it were code.
_IMPACT_EDGE_TYPES = ("imports", "imports_symbol", "calls", "instantiates",
                      "inherits", "overrides", "tests")

# Below this many commits, co-change is arithmetic on noise: with a handful of
# commits every pair of files looks coupled. Stated in the result rather than
# silently returning weak edges dressed as strong ones — degrading quietly is
# the failure this codebase keeps having to fix.
_MIN_HISTORY_FOR_COUPLING = 25


def impact(target: str, codebase: Optional[str] = None, limit: int = 12) -> dict:
    """What a change to `target` can reach, tiered by the evidence behind it."""
    key, root = _resolve_codebase(codebase)
    live = liveness(key, root=root)
    recency = live.get("recency") or {}
    vestigial = live.get("vestigial_set") or set()

    con = _db()
    try:
        nid = _resolve_node(con, key, target)
        if not nid:
            return {"target": target, "resolved": None}
        path = nid.split("#")[0]

        # ── DIRECT: things that depend on this, right now ───────────────────
        q = ",".join("?" * len(_IMPACT_EDGE_TYPES))
        rows = con.execute(
            f"SELECT src, type FROM edges WHERE codebase=? AND type IN ({q}) "
            "AND (dst=? OR dst LIKE ?)",
            (key, *_IMPACT_EDGE_TYPES, path, path + "#%")).fetchall()
        direct: dict[str, dict] = {}
        for src, typ in rows:
            sp = src.split("#")[0]
            if not sp or sp == path or is_pseudo_node(sp):
                continue
            d = direct.setdefault(sp, {"path": sp, "via": set(), "n": 0})
            d["via"].add(typ)
            d["n"] += 1

        # ── COUPLED: history, with its own strength ─────────────────────────
        # How many recorded commits touched this file at all — the denominator
        # that turns a raw count into a proportion a reader can weigh.
        touched = con.execute(
            "SELECT COUNT(*) FROM edges WHERE codebase=? AND type='changed' AND dst=?",
            (key, path)).fetchone()[0]
        co_rows = con.execute(
            "SELECT src, dst, weight FROM edges WHERE codebase=? AND type='co_change' "
            "AND (src=? OR dst=?)", (key, path, path)).fetchall()
        coupled = []
        for src, dst, w in co_rows:
            other = dst if src == path else src
            if not other or is_pseudo_node(other):
                continue
            coupled.append({
                "path": other, "commits": int(w or 0), "of": int(touched or 0),
                # The valuable ones are those with NO static link: an agent
                # reading the source can find an import for itself, and can
                # never find this.
                "hidden": other not in direct,
                "recency": round(recency.get(other, 1.0), 3),
            })
        coupled.sort(key=lambda c: (-c["commits"], c["path"]))
    finally:
        con.close()

    ranked = sorted(direct.values(), key=lambda d: -d["n"])
    for d in ranked:
        d["via"] = sorted(d["via"])
        d["recency"] = round(recency.get(d["path"], 1.0), 3)
        # A dependent nobody maintains is a weaker reason to be careful than one
        # under active work. Reported, never silently dropped — it still breaks.
        d["vestigial"] = d["path"] in vestigial
    scanned = live.get("commits_scanned") or 0
    return {
        "target": target, "resolved": nid, "path": path,
        "direct": ranked[:limit],
        "n_direct": len(ranked),
        "coupled": coupled[:limit],
        "n_coupled": len(coupled),
        # Coupling is only as good as the history behind it, and a shallow clone
        # or a squashed monorepo import has none.
        "history": {"commits": scanned,
                    "sufficient": scanned >= _MIN_HISTORY_FOR_COUPLING},
        "isolated": not ranked and not coupled,
        "target_vestigial": path in vestigial,
        "target_recency": round(recency.get(path, 1.0), 3),
    }


def get_connections(target: str, codebase: Optional[str] = None) -> dict:
    """The operational query: everything related to a node, grouped by relationship.
    Answers 'what depends on this / what does this touch' — impact analysis."""
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        nid = _resolve_node(con, key, target)
        if not nid:
            return {"target": target, "resolved": None, "node": None, "groups": {}}
        out_e = con.execute(
            "SELECT dst,type,weight,source,description FROM edges WHERE codebase=? AND src=?",
            (key, nid)).fetchall()
        in_e = con.execute(
            "SELECT src,type,weight,source,description FROM edges WHERE codebase=? AND dst=?",
            (key, nid)).fetchall()
        # Open vocabulary: group by whatever edge types EXIST, not a fixed enum.
        # Known syntactic types get a curated outgoing/incoming label; any emergent
        # type (e.g. an LLM-minted 'validates') falls back to `type` / `type_by`,
        # so new relations surface automatically with zero code change.
        g: dict[str, list] = {}
        ids: set[str] = set()
        for dst, typ, w, src_, desc in out_e:
            ids.add(dst)
            g.setdefault(_rel_out_label(typ), []).append((dst, w, typ, src_, desc, True))
        for src, typ, w, src_, desc in in_e:
            ids.add(src)
            g.setdefault(_rel_in_label(typ), []).append((src, w, typ, src_, desc, False))
        meta = _node_meta(con, key, ids)
        self_meta = _node_meta(con, key, [nid]).get(nid, {"id": nid})

        def deco(lst):
            seen, rows = set(), []
            for i, w, typ, src_, desc, outgoing in sorted(lst, key=lambda x: -x[1]):
                if i in seen:
                    continue
                seen.add(i)
                m = meta.get(i, {})
                # describe the relation from the focus node's perspective
                a, b = (self_meta, m) if outgoing else (m, self_meta)
                rows.append({"id": i, "weight": w, "kind": m.get("kind", ""),
                             "path": m.get("path", ""), "name": m.get("name", ""),
                             "summary": m.get("summary", ""),
                             "description": _edge_detail(typ, a, b, w, src_, desc)})
            return rows

        return {"target": target, "resolved": nid, "node": self_meta,
                "groups": {k: deco(v) for k, v in g.items()}}
    finally:
        con.close()


def find_definitions(name: str, codebase: Optional[str] = None, limit: int = 50) -> list[dict]:
    """Exact-name symbol definitions across EVERY indexed language (graph-backed).
    Language-agnostic by construction — it reads the symbol nodes the extractor
    already produced, with zero per-language code here. Returns
    [{path, name, kind, lineno, signature}]. Defaults to the active codebase (=
    the current workspace), so it answers for the project the user is in."""
    name = (name or "").strip()
    if not name:
        return []
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        rows = con.execute(
            "SELECT path,name,kind,lineno,signature FROM nodes "
            "WHERE codebase=? AND name=? AND kind!='file' ORDER BY path LIMIT ?",
            (key, name, limit)).fetchall()
    finally:
        con.close()
    return [{"path": r[0], "name": r[1], "kind": r[2], "lineno": r[3] or 0,
             "signature": r[4] or ""} for r in rows]


def find_references(name: str, codebase: Optional[str] = None, limit: int = 200) -> list[dict]:
    """Who references a symbol — the INCOMING calls/imports/inherits/… edges to any
    node with that name, across all languages. Returns [{path, name, kind, lineno,
    type}] of the referring nodes. `contains` (structural parent) is excluded."""
    name = (name or "").strip()
    if not name:
        return []
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        targets = [f"{r[0]}#{r[1]}" for r in con.execute(
            "SELECT path,name FROM nodes WHERE codebase=? AND name=? AND kind!='file'",
            (key, name)).fetchall()]
        if not targets:
            return []
        qmarks = ",".join("?" * len(targets))
        edges = con.execute(
            f"SELECT src,type FROM edges WHERE codebase=? AND type!='contains' "
            f"AND dst IN ({qmarks})", (key, *targets)).fetchall()
        if not edges:
            return []
        meta = _node_meta(con, key, {src for src, _ in edges})
    finally:
        con.close()
    out: list[dict] = []
    seen: set[str] = set()
    for src, typ in edges:
        if src in seen:
            continue
        seen.add(src)
        m = meta.get(src, {})
        out.append({"path": m.get("path", ""), "name": m.get("name", ""),
                    "kind": m.get("kind", ""), "lineno": m.get("lineno", 0), "type": typ})
        if len(out) >= limit:
            break
    return out


def get_graph(codebase: Optional[str] = None, focus: Optional[str] = None,
              depth: int = 1, max_nodes: int = 160) -> dict:
    """The knowledge graph for the visual view. With `focus`, returns the node's
    neighbourhood out to `depth` hops; without it, a file-level overview (files +
    import/co_change edges). Always node-capped so a big repo can't hairball."""
    key, _ = _resolve_codebase(codebase)
    con = _db()
    start = None
    try:
        if focus:
            start = _resolve_node(con, key, focus)
            if not start:
                return {"focus": focus, "resolved": None, "nodes": [], "edges": []}
            frontier, seen, collected = {start}, {start}, []
            for _ in range(max(1, int(depth))):
                if not frontier:
                    break
                ph = ",".join("?" * len(frontier))
                rows = con.execute(
                    f"SELECT src,dst,type,weight,source,description FROM edges WHERE codebase=? "
                    f"AND (src IN ({ph}) OR dst IN ({ph}))",
                    (key, *frontier, *frontier)).fetchall()
                nxt = set()
                for s, d, t, w, src_, desc in rows:
                    collected.append((s, d, t, w, src_, desc))
                    for n in (s, d):
                        if n not in seen and len(seen) < max_nodes:
                            seen.add(n)
                            nxt.add(n)
                frontier = nxt
            ids = seen
            raw = [r for r in collected if r[0] in ids and r[1] in ids]
        else:
            # File-level overview: ANY relation whose both ends are files (no '#'),
            # whatever its type — so a new file-level relation type shows up here
            # automatically, no query change needed.
            # File-level overview = ARCHITECTURE. History nodes (`update:N`) are
            # excluded here on purpose: every update touches files, so including
            # them would bury the structure under a timeline. They are available
            # in focus mode, where history is exactly what you want.
            raw = con.execute(
                "SELECT src,dst,type,weight,source,description FROM edges WHERE codebase=? "
                "AND instr(src,'#')=0 AND instr(dst,'#')=0 "
                "AND src NOT LIKE 'update:%' AND dst NOT LIKE 'update:%' "
                "ORDER BY weight DESC LIMIT ?",
                (key, max_nodes * 5)).fetchall()
            ids = set()
            for s, d, *_ in raw:
                ids.add(s)
                ids.add(d)
            ids = set(list(ids)[:max_nodes])
            raw = [r for r in raw if r[0] in ids and r[1] in ids]
        meta = _node_meta(con, key, ids)
        seen_e, edges = set(), []
        for s, d, t, w, src_, desc in raw:
            ek = (s, d, t)
            if ek in seen_e:
                continue
            seen_e.add(ek)
            edges.append({"src": s, "dst": d, "type": t, "weight": w, "source": src_,
                          "description": _edge_detail(t, meta.get(s, {"id": s}),
                                                      meta.get(d, {"id": d}), w, src_, desc)})
        return {"focus": focus, "resolved": start,
                "nodes": [meta[i] for i in ids if i in meta], "edges": edges}
    finally:
        con.close()


# ── structural consensus (deterministic graph analysis — provable, no LLM) ───
# The graph, analysed AS a graph, reveals the codebase's de-facto architecture:
# what's load-bearing (centrality), what clusters into subsystems (communities),
# and how responsibility is distributed (in/out degree). All computed from real
# edges — it's the SEMANTIC PROOF an agent needs, not an opinion. Agents read this
# (codewiki_overview) FIRST to orient before drilling into local facts.

# Reliable architectural signals weigh more than the fuzzier call graph.
_DEP_WEIGHTS = {"imports": 1.0, "imports_symbol": 1.0, "inherits": 1.0,
                "calls": 0.5, "instantiates": 0.6}
_DEP_TYPES = set(_DEP_WEIGHTS)


def _is_test_file(p: str) -> bool:
    base = p.rsplit("/", 1)[-1]
    return (p.startswith("tests/") or "/tests/" in p or base.startswith("test_")
            or base.endswith("_test.py") or base == "conftest.py")


# Not files. `env:`/`route:` are resources the code reaches; `update:<seq>` is a
# COMMIT, minted by the why-feed so history is queryable as part of the graph.
# Every one of them is a legitimate node — and none of them is architecture, so
# anything computing structure has to filter them out. Named once here because
# the omission of a single prefix in a single call site is exactly the bug this
# replaces: `update:` was filtered from the graph view but not from the
# consensus, so on any codebase whose language yields no import edges, commits
# ranked as "load-bearing core" and one appeared as a subsystem.
_PSEUDO_NODE_PREFIXES = ("env:", "route:", "update:")


def is_pseudo_node(nid: str) -> bool:
    """True for graph nodes that are not source files (see the prefixes above)."""
    return (nid or "").startswith(_PSEUDO_NODE_PREFIXES)


def _file_graph(con: sqlite3.Connection, key: str):
    """Collapse the edge set to a FILE-level graph (the architectural altitude):
    directed structural deps + an undirected coupling graph. Tests are excluded —
    they aren't part of the architecture's load-bearing core — and reliable edge
    types (imports/inherits) outweigh the fuzzier call graph so centrality reflects
    real dependency, not name-collision artifacts."""
    from collections import defaultdict
    deps: dict[tuple, float] = defaultdict(float)        # (src_file → dst_file) weighted
    und: dict[tuple, float] = defaultdict(float)         # sorted pair → coupling weight
    files: set[str] = set()
    rows = con.execute("SELECT src,dst,type,weight,source FROM edges WHERE codebase=?",
                       (key,)).fetchall()
    for src, dst, typ, w, _source in rows:
        sf, df = src.split("#")[0], dst.split("#")[0]
        # Resource nodes (env:/route:) and test files aren't architectural files —
        # keep them out of the consensus/centrality computation.
        if (sf == df or typ == "contains" or _is_test_file(sf) or _is_test_file(df)
                or is_pseudo_node(sf) or is_pseudo_node(df)):
            continue
        files.add(sf)
        files.add(df)
        w = float(w or 1)
        pair = (sf, df) if sf < df else (df, sf)
        if typ == "co_change":
            und[pair] += w
        elif typ in _DEP_TYPES:
            tw = w * _DEP_WEIGHTS[typ]
            deps[(sf, df)] += tw
            und[pair] += tw
        else:                                            # inferred semantic — softer
            und[pair] += w * 0.5
    return deps, und, files


def _pagerank(adj_out: dict, files: set, d: float = 0.85, iters: int = 30) -> dict:
    n = len(files)
    if not n:
        return {}
    pr = {f: 1.0 / n for f in files}
    out_w = {f: 0.0 for f in files}
    for (s, _t), w in adj_out.items():
        out_w[s] += w
    dangling = [f for f in files if out_w[f] == 0]
    for _ in range(iters):
        new = {f: (1 - d) / n for f in files}
        leak = d * sum(pr[f] for f in dangling) / n
        for f in files:
            new[f] += leak
        for (s, t), w in adj_out.items():
            if out_w[s]:
                new[t] += d * pr[s] * w / out_w[s]
        pr = new
    return pr


def _label_propagation(adj_un: dict, files: set, iters: int = 12) -> dict:
    """Deterministic label propagation → de-facto subsystems. Ties broken by lowest
    label so the result is stable run-to-run."""
    from collections import defaultdict
    label = {f: f for f in files}
    order = sorted(files)
    for _ in range(iters):
        changed = False
        for n in order:
            nbrs = adj_un.get(n)
            if not nbrs:
                continue
            cnt: dict[str, float] = defaultdict(float)
            for nb, w in nbrs:
                cnt[label[nb]] += w
            best = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            if best != label[n]:
                label[n] = best
                changed = True
        if not changed:
            break
    return label


def _tarjan_sccs(deps: dict, files: set) -> list[list[str]]:
    """ALL strongly connected components of the file dependency graph (iterative
    Tarjan — safe on graphs of any depth). Emitted in reverse topological order of
    the condensation: every component appears AFTER the components it depends on,
    which is exactly what the layering pass needs."""
    from collections import defaultdict
    adj: dict[str, list[str]] = defaultdict(list)
    for (s, t) in deps:
        adj[s].append(t)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: set[str] = set()
    st: list[str] = []
    nxt = 0
    sccs: list[list[str]] = []
    for start in sorted(files):
        if start in index:
            continue
        work: list[tuple[str, int]] = [(start, 0)]
        while work:
            node, pi = work[-1]
            if pi == 0:
                index[node] = low[node] = nxt
                nxt += 1
                st.append(node)
                on.add(node)
            descended = False
            nbrs = adj.get(node, [])
            for i in range(pi, len(nbrs)):
                nb = nbrs[i]
                if nb not in index:
                    work[-1] = (node, i + 1)
                    work.append((nb, 0))
                    descended = True
                    break
                if nb in on:
                    low[node] = min(low[node], index[nb])
            if descended:
                continue
            if low[node] == index[node]:
                comp = []
                while True:
                    w = st.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == node:
                        break
                sccs.append(sorted(comp))
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return sccs


def _scc_cycles(deps: dict, files: set, max_cycles: int = 8, max_size: int = 12) -> list[dict]:
    """File-level circular dependencies: the strongly connected components of
    size ≥ 2. Cycles are the architectural knots — no member can be changed,
    tested, or understood in isolation, so the consensus surfaces them."""
    cycles = [c for c in _tarjan_sccs(deps, files) if len(c) >= 2]
    cycles.sort(key=lambda c: -len(c))
    return [{"size": len(c), "files": c[:max_size]} for c in cycles[:max_cycles]]


def _layering(deps: dict, files: set, pr: dict) -> list[dict]:
    """Architectural layers — WHERE each file fundamentally sits in the stack.
    L0 = files that depend on nothing internal (the true foundations); a file's
    layer is 1 + the deepest layer it depends on. Cycles are condensed to one
    unit first so the layering is always well-defined. Deterministic, computed
    from the real dependency edges — the graph's vertical dimension, complementing
    subsystems (horizontal) and centrality (importance)."""
    comps = _tarjan_sccs(deps, files)               # reverse topological order
    comp_of: dict[str, int] = {}
    for i, c in enumerate(comps):
        for f in c:
            comp_of[f] = i
    cdeps: dict[int, set[int]] = {i: set() for i in range(len(comps))}
    for (s, t) in deps:
        a, b = comp_of.get(s), comp_of.get(t)
        if a is not None and b is not None and a != b:
            cdeps[a].add(b)
    level: dict[int, int] = {}
    for i, _c in enumerate(comps):                  # deps of i are already levelled
        level[i] = 1 + max((level[j] for j in cdeps[i]), default=-1)
    by_level: dict[int, list[str]] = {}
    for i, c in enumerate(comps):
        by_level.setdefault(level[i], []).extend(c)
    out = []
    for lv in sorted(by_level):
        fs = sorted(by_level[lv], key=lambda f: -pr.get(f, 0))
        out.append({"level": lv, "n": len(fs), "files": fs[:8]})
    return out[:12]


def _subsystem_name(files_in: list[str], hub: str) -> str:
    from collections import Counter
    tops = Counter(f.split("/")[0] for f in files_in if "/" in f)
    if tops:
        return tops.most_common(1)[0][0]
    return Path(hub).stem


# Test code describes how software is VERIFIED, not what it does — and in a
# mature project it swamps everything: Django's most depended-on symbol is
# `assertRaisesMessage` at 2322 callers, and its commonest verbs are "test",
# "testing", "regression". A summary built from that says the project is about
# testing. The patterns below are naming conventions shared across ecosystems
# (test_x.py, x_test.go, x.spec.ts, a tests/ or spec/ directory), not a rule
# about any one language or framework.
_NOT_TEST = (
    " AND LOWER(n.path) NOT LIKE 'test%'"
    " AND LOWER(n.path) NOT LIKE '%/test%'"
    " AND LOWER(n.path) NOT LIKE '%/spec/%'"
    " AND LOWER(n.path) NOT LIKE '%_test.%'"
    " AND LOWER(n.path) NOT LIKE '%.test.%'"
    " AND LOWER(n.path) NOT LIKE '%.spec.%'"
    " AND LOWER(n.path) NOT LIKE '%conftest%'"
)


def _capability_rows(con, key: str, *, kinds: tuple, paths: Optional[list] = None,
                     public_only: bool = False, rank_by_dependents: bool = False,
                     limit: Optional[int] = None) -> list:
    """The ONE place that reads symbols used to describe what a codebase DOES.

    Three separate query strings each used to apply `_NOT_TEST` by hand — one
    per consumer (per-subsystem capabilities, the whole-codebase core, the
    characteristic-verbs count). That is a duplicated CALL SITE, not duplicated
    logic: the string was shared, but nothing stopped a future fourth query
    from being written without it, and nothing would have failed if it was —
    test code would quietly re-enter one summary while the others stayed clean.
    Routing every such query through here removes the chance to forget: there
    is exactly one place capability rows are read from, so there is exactly
    one place the exclusion has to be right.

    Returns rows of (kind, name, path, summary[, dependents]).
    """
    where = ["n.codebase=?", "n.summary IS NOT NULL", "n.summary != ''",
             "n.kind IN (%s)" % ",".join("?" * len(kinds))]
    params: list = [key, *kinds]
    if public_only:
        where.append("substr(n.name,1,1) != '_'")
    if paths:
        where.append("n.path IN (%s)" % ",".join("?" * len(paths)))
        params.extend(paths)
    where_sql = " AND ".join(where) + _NOT_TEST

    if rank_by_dependents:
        select = ("n.kind, n.name, n.path, n.summary, "
                 "(SELECT COUNT(*) FROM edges e WHERE e.codebase=n.codebase "
                 " AND e.dst = n.path || '#' || n.name) AS d")
        order = ("ORDER BY d DESC, "
                "CASE n.kind WHEN 'class' THEN 0 WHEN 'function' THEN 1 ELSE 2 END, "
                "LENGTH(n.summary) DESC")
    else:
        select, order = "n.kind, n.name, n.path, n.summary", "ORDER BY LENGTH(n.summary) DESC"

    sql = f"SELECT {select} FROM nodes n WHERE {where_sql} {order}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return con.execute(sql, params).fetchall()


def _characteristic_actions(key: str, limit: int = 6) -> list[str]:
    """What the code spends itself DOING — the leading verb of every action's
    description, across the WHOLE codebase.

    A system is characterised by the operations it repeats, and this reads them
    off without knowing anything about the domain. Its own connection: run on a
    shared one, after other statements, the cursor came back empty.
    """
    import re as _re
    from collections import Counter
    verbs: Counter = Counter()
    con = _db()
    try:
        rows = _capability_rows(con, key, kinds=("function", "method"))
    finally:
        con.close()
    # Docstring mood is not consistent even inside one project — "Write a
    # record" and "Writes a record" both occur — so third-person forms are
    # folded onto the base form. Without this the list mixes the two ("writes,
    # given, add and get") and counts one operation as two. Endings like -ss,
    # -us and -is are nouns far more often than verbs (Address, Status,
    # Analysis), so they are left alone.
    def _base(v: str) -> str:
        if len(v) < 4 or not v.endswith("s") or v.endswith(("ss", "us", "is")):
            return v
        if v.endswith("ies"):
            return v[:-3] + "y"
        if v.endswith(("ches", "shes", "xes", "sses")):
            return v[:-2]
        return v[:-1]

    # Words that open a docstring without naming an operation: a type ("Dict of
    # headers"), a comparison ("Like send, but ..."), a premise ("Given a
    # path, ..."). Conventions of how docstrings are written, in any project
    # about anything — the same reason "return(s)" is here: it describes a
    # signature, not what the software is for.
    _NOT_AN_OPERATION = {
        "return", "returns", "the", "this", "internal", "helper", "same", "one",
        "true", "false", "convenience", "alias", "given", "like", "dict", "list",
        "tuple", "str", "bool", "int", "note", "wrapper", "shorthand", "deprecated",
    }
    for row in rows:
        doc = (row[3] or "").strip()
        m = _re.match(r"([A-Za-z]{3,})", doc)
        if not m:
            continue
        # PASSIVE openings describe how a symbol is REACHED, not what the
        # software does: "Called by the producer", "Used by the scheduler".
        # A rule rather than another word in the list above, so it holds for
        # whatever participle a codebase happens to favour.
        if _re.match(r"[A-Za-z]+ed\s+by\b", doc, _re.I):
            continue
        v = _base(m.group(1).lower())
        if v not in _NOT_AN_OPERATION:
            verbs[v] += 1
    return [v for v, n in verbs.most_common(limit * 2) if n > 2][:limit]


# ── liveness: which of the graph is still ALIVE ──────────────────────────────
# The question that has to be asked before anything is said about a codebase:
# is this part still being used, or is it just still present?
#
# Every source of knowledge about code fails in its OWN way, and the failures do
# not correlate: documents go stale because they are written once; STRUCTURE
# goes vestigial because dead code keeps every edge it ever had; names lie
# because they are chosen before the behaviour settles; recency alone is noise
# because a typo fix is not significance. So nothing here trusts one signal.
# A claim survives when two that fail independently agree.
#
# MEASURED, not asserted: in this repo `Atlas.write` has 59 dependents and had
# not been touched in 42 of the codebase's 43 commits, with no recorded change
# referencing it — and it opened the summary, because dependents were the only
# thing being counted. Connectivity alone finds the oldest plumbing in a repo;
# connectivity x recency finds what the repo currently IS.
_RECENCY_WINDOW = 2000        # commits scanned; bounds the cost on old repos
# A file counts as vestigial when its last revision is older than this share of
# the history that was scanned. A QUANTILE of the repo's own clock, never a
# number of days or commits: "untouched for 200 commits" means nothing without
# knowing whether the repo has 210 commits or 200,000.
_VESTIGIAL_QUANTILE = 0.75


def file_recency(root: str | Path, window: int = _RECENCY_WINDOW) -> tuple[dict, int]:
    """{path: how many commits back it was last touched}, and commits scanned.

    ONE git call for the whole repository. Asking `git log -1 -- <file>` per file
    is the obvious implementation and it is unusable: this repo would spend 927
    subprocesses to answer one question, on a path that runs during an ordinary
    summary read.
    """
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "log", f"-n{int(window)}", "--format=%x00",
             "--name-only", "--no-renames"],
            capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            return {}, 0
    except Exception:
        return {}, 0
    rec: dict = {}
    idx = -1
    for line in r.stdout.splitlines():
        if line.startswith("\x00"):
            idx += 1
            continue
        p = line.strip()
        if p and p not in rec:
            rec[p] = idx          # log is newest-first, so first sighting is the latest
    return rec, idx + 1


_liveness_cache: dict = {}
_LIVENESS_TTL = 90.0


def _liveness_generation(key: str) -> tuple:
    """The state of everything liveness is computed from: the structure index
    and the why-feed. Two cheap indexed reads, against a git log per call."""
    con = _db()
    try:
        n_whys = con.execute("SELECT COUNT(*) FROM whys WHERE codebase=?",
                             (key,)).fetchone()[0]
    except Exception:
        n_whys = -1
    finally:
        con.close()
    return (_current_indexed_at(key), n_whys)


def liveness(codebase: Optional[str] = None, root: str | Path | None = None) -> dict:
    """How alive each indexed file is, on signals that fail independently.

    Returns {commits_scanned, recency{path: 0..1}, worked_on{paths}, vestigial[],
    n_vestigial, n_scored}. `recency` is 1.0 for "changed in the newest commit"
    and approaches 0.0 for "untouched across the whole scanned history".

    DEGRADES BY DROPPING AXES, never by guessing: with no git history every file
    scores 1.0 and liveness stops discriminating, which leaves callers exactly
    where they were before rather than inventing an order.
    """
    key, resolved = _resolve_codebase(codebase)
    root = Path(root or resolved or ".")
    # MEMOISED, because liveness is no longer a summary-only concern: impact,
    # connections and search all consult it, and each call otherwise costs a
    # `git log` over the whole repository. Validated against the index
    # generation the same way index_staleness is — a verdict measured from a
    # graph that has since been rebuilt is exactly the stale answer this whole
    # mechanism exists to prevent.
    # Validated against BOTH inputs, because liveness is computed from two
    # independent sources and either can move without the other. Keying on the
    # index generation alone meant a why recorded after the memo was taken did
    # not clear it — so an agent that wrote down why a file matters would still
    # be told, for the next ninety seconds, that nothing references it. With
    # write-back now automatic on every session close, that window would have
    # been hit constantly.
    gen = _liveness_generation(key)
    hit = _liveness_cache.get(key)
    if hit and (time.time() - hit[0]) < _LIVENESS_TTL and hit[1] == gen:
        return hit[2]

    rec, total = file_recency(root)

    con = _db()
    try:
        paths = [r[0] for r in con.execute(
            "SELECT DISTINCT path FROM nodes WHERE codebase=? AND path IS NOT NULL "
            "AND path != ''", (key,)) if not str(r[0]).startswith(("env:", "route:"))]
        # INTENT — the files recorded work has actually touched. The why-feed is
        # the only signal here that a human wrote on purpose.
        worked: set = set()
        for (fj,) in con.execute(
                "SELECT files FROM whys WHERE codebase=? ORDER BY seq DESC LIMIT 60", (key,)):
            try:
                worked |= {str(f) for f in (_loads(fj) or [])}
            except Exception:
                continue
    finally:
        con.close()

    recency: dict = {}
    for p in paths:
        back = rec.get(p)
        # Not in the log = never committed (new, untracked, or ignored). It is on
        # disk now, so it is treated as current rather than punished for having
        # no history to be measured against.
        recency[p] = 1.0 if (not total or back is None) else max(0.0, 1.0 - (back / total))

    cut = 1.0 - _VESTIGIAL_QUANTILE
    # TWO signals, both failing independently: old in git AND never named by a
    # recorded change. Either alone is a false positive waiting to happen — a
    # stable utility is old on purpose, and plenty of live code has no why yet.
    vestigial = sorted((p for p in paths
                        if total and recency[p] < cut and p not in worked),
                       key=lambda p: recency[p])
    res = {
        "commits_scanned": total,
        "recency": recency,
        "worked_on": worked,
        "vestigial": vestigial[:20],
        "vestigial_set": set(vestigial),
        "n_vestigial": len(vestigial),
        "n_scored": len(paths),
    }
    _liveness_cache[key] = (time.time(), gen, res)
    return res


def summary_evidence(codebase: Optional[str] = None, whys: int = 12) -> dict:
    """Everything a whole-codebase summary is written FROM — gathered, not judged.

    Deterministic and cheap: it reads the graph that is already built. Keeping
    the evidence separate from the prose is what lets the summary degrade well —
    with no model available the facts still render, and when a model does write
    it up, it is writing from measurements rather than from its own impression
    of the code.
    """
    key, root = _resolve_codebase(codebase)
    con = _db()
    try:
        meta = con.execute(
            "SELECT display, n_files, n_symbols, indexed_at FROM codebases WHERE codebase=?",
            (key,)).fetchone()
        # Language mix, straight from the indexed paths.
        langs: dict[str, int] = {}
        for (p,) in con.execute(
                "SELECT DISTINCT path FROM nodes WHERE codebase=? AND path IS NOT NULL", (key,)):
            ext = Path(p).suffix.lower()
            if ext:
                langs[ext] = langs.get(ext, 0) + 1
        # The recorded intent behind recent work — what the codebase has been
        # BECOMING, which structure alone cannot say.
        recent = [
            {"seq": r[0], "subject": r[1], "why": r[2], "intent": r[3]}
            for r in con.execute(
                "SELECT seq, subject, why, intent FROM whys WHERE codebase=? "
                "ORDER BY ts DESC, seq DESC LIMIT ?", (key, max(1, whys)))
        ]
        n_whys = con.execute("SELECT COUNT(*) FROM whys WHERE codebase=?", (key,)).fetchone()[0]
    finally:
        con.close()

    cons = get_consensus(codebase=key)

    # WHAT IT DOES, not what shape it is. Degree counts describe the wiring; a
    # reader asking "what is this system" needs the things the code says about
    # ITSELF — the docstrings on its classes and functions, the surface it
    # exposes, and the intent recorded behind its changes. Structure is kept
    # only as the grouping, never as the answer.
    con = _db()
    try:
        capabilities: list[dict] = []
        _used_labels: set = set()
        # Subsystems are only the GROUPING. Community detection finds none in a
        # small codebase, which silently produced an empty summary for exactly
        # the projects easiest to describe — so fall back to the whole thing as
        # one group. The docstrings exist either way.
        groups = [(g.get("name"), (g.get("files") or [])[:40])
                  for g in (cons.get("subsystems") or [])[:8]]
        if not groups:
            groups = [("", [])]
        for sub_name, files in groups:
            if not files:
                files = [r[0] for r in con.execute(
                    "SELECT DISTINCT path FROM nodes WHERE codebase=? AND path IS NOT NULL "
                    "LIMIT 40", (key,))]
            if not files:
                continue
            # A repo whose packages all live under one directory gives every
            # cluster the same name ("django"), so the summary repeated "The
            # django part of it" for each. Fall back to what actually separates
            # them: the directory their centre sits in.
            label = sub_name or ""
            if not label or label in _used_labels:
                hub = files[0] if files else ""
                parent = str(Path(hub).parent).replace("\\", "/")
                label = parent if parent and parent != "." else (label or "it")
            _used_labels.add(label)
            sub = {"name": label}
            # RANK BY HOW MUCH DEPENDS ON IT. Sampling by kind and docstring
            # length surfaced whatever happened to sort first — a cursor
            # helper described the system while `dispatch` went unmentioned.
            # What a codebase leans on hardest is what it is for, and the call
            # graph already knows it; no importance list is maintained.
            rows = _capability_rows(con, key, kinds=("class", "function", "method"),
                                    paths=files, public_only=True,
                                    rank_by_dependents=True, limit=6)
            does = [{"kind": r[0], "name": r[1], "path": r[2], "does": r[3][:160]}
                    for r in rows if not (r[3] or "").startswith(("py ·", "md ·", "html ·"))]
            if does:
                capabilities.append({"subsystem": sub.get("name"), "provides": does})

        # THE WHOLE CODEBASE, not a sample of each part. Per-subsystem sampling
        # answers "what is in this folder"; a reader asking what the SYSTEM does
        # needs what the system as a whole leans on. Ranked globally by how much
        # of the codebase depends on each thing, so the answer is emergent from
        # the call graph rather than assembled from folder listings.
        core_caps = [
            {"name": r[1], "kind": r[0], "path": r[2], "does": (r[3] or "")[:160],
             "depended_on": r[4]}
            for r in _capability_rows(con, key, kinds=("class", "function", "method"),
                                      public_only=True, rank_by_dependents=True, limit=10)
            if not (r[3] or "").startswith(("py ·", "md ·", "html ·"))]

        routes = [r[0] for r in con.execute(
            "SELECT DISTINCT summary FROM nodes WHERE codebase=? AND kind='route' "
            "AND summary != '' ORDER BY summary LIMIT 40", (key,))]
        n_routes = con.execute(
            "SELECT COUNT(*) FROM nodes WHERE codebase=? AND kind='route'", (key,)).fetchone()[0]
        # What the system is entered THROUGH — the shape of its front door.
        entries = [r[0] for r in con.execute(
            "SELECT DISTINCT path FROM nodes WHERE codebase=? AND kind='function' "
            "AND name IN ('main','cli','run','serve','start') LIMIT 8", (key,))]
        # The SEMANTIC layer — relations no parser can see, inferred and stored
        # by the enricher. 'orchestrates', 'delegates_routing', 'validates' say
        # how the system works in words a reader already understands, which is
        # exactly what a "how does it do it" paragraph is made of. Nothing read
        # these before; they were computed and then left in the table.
        inferred = [{"src": r[0], "dst": r[1], "type": r[2]} for r in con.execute(
            "SELECT src, dst, type FROM edges WHERE codebase=? AND source='inferred' "
            "ORDER BY type LIMIT 24", (key,))]
    finally:
        con.close()

    # LIVENESS. Ranking by dependents alone answers "what is imported most",
    # which in every codebase is its oldest utility. Multiplying by how recently
    # the file was worked on answers the question that was actually asked: what
    # is this system, now. The unranked list stays as `core_capabilities` so a
    # caller can still see raw structural weight.
    live = liveness(key, root=root)
    _rec = live.get("recency") or {}

    def _score(c: dict) -> float:
        # Dependents are DAMPED. They span three orders of magnitude in a real
        # codebase (614 against 23 here), so multiplying recency by the raw count
        # lets one much-imported utility outweigh any amount of evidence that it
        # is no longer where the work is. The log keeps the ordering that
        # connectivity gives while letting recency actually decide.
        import math
        r = _rec.get(c.get("path") or "", 1.0)
        return math.log1p(c.get("depended_on") or 0) * r

    live_core = sorted(
        ({**c, "recency": round(_rec.get(c.get("path") or "", 1.0), 3),
          "live_score": round(_score(c), 3)} for c in core_caps),
        key=lambda c: -c["live_score"])

    return {
        "capabilities": capabilities,
        "core_capabilities": core_caps,
        "live_core": live_core,
        "liveness": {k: v for k, v in live.items() if k not in ("recency", "worked_on")},
        "inferred_relations": inferred,
        "characteristic_actions": _characteristic_actions(key),
        "routes": routes, "n_routes": n_routes,
        "entry_points": entries,
        "codebase": key,
        "display": (meta[0] if meta else Path(key).name),
        "root": str(root),
        "files": (meta[1] if meta else 0),
        "symbols": (meta[2] if meta else 0),
        "indexed_at": (meta[3] if meta else 0),
        "languages": sorted(langs.items(), key=lambda kv: -kv[1])[:8],
        "hubs": cons.get("hubs", [])[:8],
        "foundations": cons.get("foundations", [])[:6],
        "orchestrators": cons.get("orchestrators", [])[:6],
        "subsystems": cons.get("subsystems", [])[:10],
        "layers": cons.get("layers", [])[:12],
        "cycles": cons.get("cycles", [])[:5],
        "dep_edges": cons.get("n_dep_edges", 0),
        "recorded_changes": n_whys,
        "recent": recent,
        "staleness": index_staleness(key, root=root),
    }


def get_consensus(codebase: Optional[str] = None) -> dict:
    """The structural consensus: load-bearing core (PageRank centrality), subsystems
    (community detection), and responsibility bands (in/out degree). Deterministic."""
    from collections import defaultdict
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        deps, und, files = _file_graph(con, key)
        meta = con.execute("SELECT n_files FROM codebases WHERE codebase=?", (key,)).fetchone()
    finally:
        con.close()
    if not files:
        return {"codebase": key, "n_files": (meta[0] if meta else 0), "n_dep_edges": 0,
                "hubs": [], "foundations": [], "orchestrators": [], "subsystems": [],
                "cycles": [], "layers": [],
                "hint": "No structural edges yet — index a codebase with code relationships."}

    in_deg: dict[str, int] = defaultdict(int)
    out_deg: dict[str, int] = defaultdict(int)
    for (sf, df) in deps:
        out_deg[sf] += 1
        in_deg[df] += 1
    pr = _pagerank(deps, files)

    # undirected adjacency for community detection
    adj_un: dict[str, list] = defaultdict(list)
    for (a, b), w in und.items():
        adj_un[a].append((b, w))
        adj_un[b].append((a, w))
    labels = _label_propagation(adj_un, files)
    groups: dict[str, list] = defaultdict(list)
    for f, lab in labels.items():
        groups[lab].append(f)

    def row(f):
        return {"path": f, "score": round(pr.get(f, 0), 5),
                "in_deg": in_deg.get(f, 0), "out_deg": out_deg.get(f, 0)}

    hubs = sorted(files, key=lambda f: -pr.get(f, 0))[:15]
    foundations = sorted(files, key=lambda f: (-in_deg.get(f, 0), out_deg.get(f, 0)))[:10]
    orchestrators = sorted(files, key=lambda f: (-out_deg.get(f, 0), in_deg.get(f, 0)))[:10]

    subsystems = []
    for lab, fs in groups.items():
        if len(fs) < 3:
            continue
        hub = max(fs, key=lambda f: pr.get(f, 0))
        subsystems.append({"name": _subsystem_name(fs, hub), "size": len(fs), "hub": hub,
                           "files": sorted(fs, key=lambda f: -pr.get(f, 0))[:6]})
    subsystems.sort(key=lambda s: -s["size"])

    return {"codebase": key, "n_files": (meta[0] if meta else len(files)),
            "n_dep_edges": len(deps), "n_components": len([g for g in groups.values() if len(g) >= 3]),
            "hubs": [row(f) for f in hubs],
            "foundations": [row(f) for f in foundations if in_deg.get(f, 0)],
            "orchestrators": [row(f) for f in orchestrators if out_deg.get(f, 0)],
            "subsystems": subsystems[:10],
            "cycles": _scc_cycles(deps, files),
            "layers": _layering(deps, files, pr)}


# ── dynamic semantic ontology (LLM-inferred, open vocabulary) ────────────────

# The deterministic backbone the inference pass must NOT re-mint (those edges are
# already known and exact). Everything else is open — the model invents the type.
_STATIC_TYPES = {"imports", "imports_symbol", "calls", "instantiates",
                 "inherits", "contains", "overrides", "co_change"}

_INFER_PROMPT = """You are extracting a knowledge graph from ONE source file ({lang}). Work ONLY from
the text below — never guess, never invent names.

File: {path}
Symbols already known in this file (you may use these as "from"):
{symbols}

You may link TO only these known code entities (use the EXACT name): {candidates}

Relation types already in use (REUSE one if it fits; only coin a new short verb_phrase if none fits): {existing}

FILE CONTENT:
<<<
{text}
>>>

Extract real relationships. For each item give:
  "from": "{filename}" (this file) OR one of its own symbols listed above
  "to":   one of the KNOWN ENTITIES listed above — exact name, nothing else
  "type": {type_hint}
  "description": one sentence — how they relate and the EFFECT if one changes
  "quote": a SHORT exact line copied VERBATIM from the FILE CONTENT above that proves this relation

HARD RULES (anti-hallucination — obey strictly):
- Every relation MUST include a "quote" copied EXACTLY from the file content. If you cannot quote it, DO NOT include it.
- "to" MUST be one of the listed known entities. Never reference anything not in that list.
- Return ONLY a JSON array, at most {maxrel} items. If nothing is supported by the text, return [].
"""


def _slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (s or "").strip().lower()).strip("_")
    return s[:24]


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _parse_rel_json(raw: str) -> list[dict]:
    if not raw:
        return []
    i, j = raw.find("["), raw.rfind("]")
    if i < 0 or j < 0 or j < i:
        return []
    try:
        data = json.loads(raw[i:j + 1])
        return [d for d in data if isinstance(d, dict)]
    except Exception:
        return []


async def infer_relations(codebase: Optional[str] = None, *, complete=None,
                          max_files: int = 8, max_rel_per_file: int = 8,
                          max_chars: int = 8000, full: bool = False) -> dict:
    """Language-agnostic, EVIDENCE-GROUNDED ontology growth. An LLM reads each file's
    raw text (any language — this is the language-agnostic extractor) and proposes
    relations to EXISTING nodes. `complete` is an async (prompt:str)->str, injected so
    this is model/tier-decoupled and testable.

    Anti-hallucination guards (the whole point — an ungrounded LLM would amplify noise):
      1. CLOSED-WORLD targets — `to`/`from` must resolve to nodes that already exist;
         the model can't invent files or symbols.
      2. TOKEN-SCOPED candidates — a node is only an allowed target if its name
         literally appears as a token in the file (the file must actually mention it).
      3. EVIDENCE GROUNDING — every edge must carry a `quote` that is verified to be a
         real substring of the file; unverifiable claims are dropped.
      4. NO FACT SHADOWING — for languages we parse with AST, syntactic types are
         rejected (already exact); the PK also prevents duplicating a known edge.
      5. PROVENANCE — stored source='inferred' (UI marks them), preserved across reindex.
    Edges are added only for files not yet covered AT THEIR CURRENT CONTENT — coverage
    is tracked per file via `file_extract.inferred_hash` against `file_extract.hash`,
    not by "does an inferred edge already exist" (that older signal could never notice
    a file changing after its one inference pass, so a stale edge from months ago just
    stayed forever, unreconsidered). By default a call is a bounded TRICKLE (`max_files`,
    idle cycles fan out over time); `full=True` processes every not-yet-covered file in
    this one call — the on-demand "build the whole ontology now" path (a fresh codebase
    connect, not idle enrichment).
    """
    if complete is None:
        return {"files": 0, "edges": 0, "types": [], "skipped": "no model"}
    key, root = _resolve_codebase(codebase)
    con = _db()
    try:
        nodes = con.execute(
            "SELECT kind,path,name,signature,summary FROM nodes WHERE codebase=?", (key,)).fetchall()
        hash_by_path: dict[str, str] = {}
        inferred_by_path: dict[str, str] = {}
        for p, h, ih in con.execute(
                "SELECT path,hash,inferred_hash FROM file_extract WHERE codebase=?", (key,)):
            hash_by_path[p] = h
            inferred_by_path[p] = ih
        existing_types = [r[0] for r in con.execute(
            "SELECT DISTINCT type FROM edges WHERE codebase=? AND source!='git'", (key,)).fetchall()]
        if root is None:
            rr = con.execute("SELECT root FROM codebases WHERE codebase=?", (key,)).fetchone()
            root = Path(rr[0]) if rr and rr[0] else None
    finally:
        con.close()
    if not root:
        return {"files": 0, "edges": 0, "types": [], "skipped": "no root on disk"}

    short_index: dict[str, list[str]] = {}      # short name → [node ids]
    by_file_syms: dict[str, list[dict]] = {}
    files: list[str] = []
    for kind, path, name, sig, summ in nodes:
        if name:
            nid = f"{path}#{name}"
            by_file_syms.setdefault(path, []).append(
                {"id": nid, "name": name, "sig": sig, "summary": summ, "kind": kind})
            short_index.setdefault(name.split(".")[-1], []).append(nid)
        else:
            files.append(path)
            stem = Path(path).stem
            if len(stem) > 2:
                short_index.setdefault(stem, []).append(path)

    stale = [p for p in files if hash_by_path.get(p, "") != inferred_by_path.get(p, "\0")]
    cand_files = sorted(stale, key=lambda p: -len(by_file_syms.get(p, [])))
    if not full:
        cand_files = cand_files[:max_files]
    touched: set[str] = set()
    total, types = 0, set()
    con = _db()

    def _mark_covered(p: str) -> None:
        # Coverage means "we looked at this content", not "we found a relation" —
        # an empty/no-candidate file legitimately has nothing to infer, and without
        # this it would be re-picked forever (the old edges-based `done` check had
        # exactly that hole for any file that never produced an edge).
        con.execute("UPDATE file_extract SET inferred_hash=? WHERE codebase=? AND path=?",
                    (hash_by_path.get(p, ""), key, p))
        touched.add(p)

    try:
        for path in cand_files:
            try:
                text = (root / path).read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue          # I/O hiccup — leave stale, retry next cycle
            if not text.strip():
                _mark_covered(path)
                continue
            text = text[:max_chars]
            norm_text = _norm_ws(text)
            tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{1,}", text))
            own_syms = by_file_syms.get(path, [])
            own_short = {s["name"].split(".")[-1]: s["id"] for s in own_syms}
            # Allowed targets: known nodes (outside this file) whose name is a token
            # here AND resolves unambiguously, plus this file's own symbols.
            cand_to: dict[str, str] = {}
            for short, ids in short_index.items():
                if short in tokens:
                    ext = [i for i in ids if i.split("#")[0] != path]
                    if len(ext) == 1:
                        cand_to[short] = ext[0]
            for short, i in own_short.items():
                cand_to.setdefault(short, i)
            if not cand_to:
                _mark_covered(path)
                continue
            fname = Path(path).name
            has_ast = _ast_available((root / path).suffix.lower())
            sym_lines = "\n".join(
                f"- {s['name']} :: {s['sig'] or s['kind']}" + (f" — {s['summary']}" if s['summary'] else "")
                for s in own_syms[:30]) or "(none pre-extracted for this file type)"
            type_hint = ("semantic INTENT — e.g. validates, configures, orchestrates, guards, "
                         "persists; NOT calls/imports/inherits/contains (already known here)"
                         if has_ast else
                         "e.g. imports, calls, renders, registers, configures, defines, validates")
            prompt = _INFER_PROMPT.format(
                lang=(root / path).suffix.lstrip(".") or "text", path=path, filename=fname,
                symbols=sym_lines, candidates=", ".join(sorted(cand_to)[:60]),
                existing=", ".join(sorted(set(existing_types))[:30]) or "(none yet)",
                text=text, type_hint=type_hint, maxrel=max_rel_per_file)
            try:
                raw = await complete(prompt)
            except Exception:
                continue          # transient model failure — leave stale, retry next cycle
            _mark_covered(path)
            for r in _parse_rel_json(raw)[:max_rel_per_file]:
                frm = str(r.get("from", "")).strip()
                to = str(r.get("to", "")).strip()
                typ = _slug(str(r.get("type", "")))
                desc = str(r.get("description", "")).strip()[:400]
                quote = str(r.get("quote", "")).strip()
                if not (frm and to and typ) or len(quote) < 4:
                    continue
                if _norm_ws(quote)[:160] not in norm_text:        # GROUNDING gate
                    continue
                if has_ast and typ in _STATIC_TYPES:              # don't shadow AST facts
                    continue
                fkey, tkey = frm.split(".")[-1], to.split(".")[-1]
                sid = own_short.get(fkey) or (
                    path if frm in (fname, path, Path(path).stem, "file") else None)
                did = cand_to.get(tkey)
                if not sid or not did or sid == did:
                    continue
                cur = con.execute(
                    "INSERT OR IGNORE INTO edges(codebase,src,dst,type,weight,source,description) "
                    "VALUES(?,?,?,?,1,'inferred',?)", (key, sid, did, typ, desc))
                if cur.rowcount:
                    types.add(typ)
                    total += 1
        # If this call reached every file that was stale (a full=True sweep, or a
        # trickle that happened to finish the tail), the codebase is fully covered
        # by the CURRENT structure — record that snapshot so `ontology_coverage`
        # can report it cheaply, without rescanning file_extract.
        if touched and not (set(stale) - touched):
            sig = _ontology_fingerprint(hash_by_path)
            con.execute("UPDATE codebases SET ontology_sig=? WHERE codebase=?", (sig, key))
        con.commit()
    finally:
        con.close()
    return {"files": len(cand_files), "edges": total, "types": sorted(types)}


def _ontology_fingerprint(hash_by_path: dict[str, str]) -> str:
    """Stable fingerprint of 'every file's content as of the last full ontology
    pass' — cheap to compare against later without rescanning file_extract row
    by row just to answer 'is this still fully covered'."""
    blob = "\n".join(f"{p}:{h}" for p, h in sorted(hash_by_path.items()))
    return hashlib.sha1(blob.encode("utf-8", errors="replace")).hexdigest()


def ontology_coverage(codebase: Optional[str] = None) -> dict:
    """How much of the codebase's CURRENT content the LLM ontology pass
    (`infer_relations`) has actually looked at. Pure read — no model call, safe
    from the bare CLI. `complete` compares live per-file hashes (precise: one
    changed file does not make the whole report stale); `sig`/`full_pass_at`
    reflect the coarser 'was a complete sweep ever recorded' marker that
    `infer_relations` writes once nothing is left stale."""
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        files = {p for (p,) in con.execute(
            "SELECT path FROM nodes WHERE codebase=? AND kind='file'", (key,))}
        hash_by_path: dict[str, str] = {}
        inferred_by_path: dict[str, str] = {}
        for p, h, ih in con.execute(
                "SELECT path,hash,inferred_hash FROM file_extract WHERE codebase=?", (key,)):
            hash_by_path[p] = h
            inferred_by_path[p] = ih
        row = con.execute("SELECT ontology_sig FROM codebases WHERE codebase=?", (key,)).fetchone()
    finally:
        con.close()
    total = len(files)
    done = sum(1 for p in files if hash_by_path.get(p, "") == inferred_by_path.get(p, "\0"))
    complete = total > 0 and done == total
    return {"codebase": key, "files_total": total, "files_done": done,
            "pct": round(100 * done / total, 1) if total else 0.0,
            "complete": complete, "stale": not complete,
            "sig": (row[0] if row else "") or ""}


# ── node meaning (LLM one-line "what it does + why it matters") ───────────────
# LANGUAGE-AGNOSTIC by construction: the model reads the symbol's raw code snippet
# (any language) plus its GRAPH POSITION (in/out degree, role) — never any
# language-specific parsing. So the same algorithm enriches Python, JS/TS, or an
# LLM-only language identically. Importance comes from the graph, not a hardcode.
_SUMMARIZE_PROMPT = """Label ONE code symbol for a knowledge graph. In ONE sentence (≤ 22 words):
say what it DOES and why it MATTERS. State the single truth — no fluff, don't restate the
name, don't begin with "This function/class".

Symbol: {name}  ({kind}, {lang})
Signature: {sig}
Graph position: depended on by {in_deg}, depends on {out_deg}{rolepart}.{relpart}

CODE:
<<<
{snippet}
>>>
Return ONLY the one-line description."""


def _node_snippet(root, path: str, lineno: int, max_chars: int) -> str:
    """Read the symbol's source — from its line for a bounded window. Pure text,
    so it works for ANY language (no parser involved)."""
    try:
        lines = (Path(root) / path).read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    start = max(0, int(lineno or 1) - 1)
    return "\n".join(lines[start:start + 60])[:max_chars]


def _refresh_node_fts(con, key: str, kind: str, path: str, name: str) -> None:
    """Rebuild a symbol's FTS row so a new summary becomes searchable."""
    row = con.execute(
        "SELECT signature,summary,logic FROM nodes WHERE codebase=? AND kind=? AND path=? AND name=?",
        (key, kind, path, name)).fetchone()
    if not row:
        return
    sig, summ, logic = row
    lg = _loads(logic) if logic else {}
    lg_terms = " ".join([lg.get("role", "")] + lg.get("effects", []))
    con.execute("DELETE FROM node_fts WHERE codebase=? AND kind=? AND path=? AND name=?",
                (key, kind, path, name))
    con.execute("INSERT INTO node_fts(codebase,kind,path,name,body) VALUES(?,?,?,?,?)",
                (key, kind, path, name, f"{name} {sig} {summ} {path} {lg_terms}"))


async def summarize_nodes(codebase: Optional[str] = None, *, complete=None,
                          max_nodes: int = 8, max_snippet: int = 1600) -> dict:
    """Give un-summarized symbols a one-line 'what it does + why it matters', via
    the injected `complete` (model-decoupled, testable). Highest-IMPORTANCE symbols
    (by graph degree) first, so the most load-bearing code gets meaning soonest;
    bounded per call so idle cycles fan out across the codebase. Read-only w.r.t.
    code. Importance is read from the graph, not hardcoded — works on any language."""
    if complete is None:
        return {"nodes": 0, "skipped": "no model"}
    key, root = _resolve_codebase(codebase)
    con = _db()
    try:
        cands = con.execute(
            "SELECT kind,path,name,signature,lineno FROM nodes "
            "WHERE codebase=? AND kind!='file' AND (summary IS NULL OR summary='')",
            (key,)).fetchall()
        if not cands:
            return {"nodes": 0, "skipped": "all summarized"}
        if root is None:
            rr = con.execute("SELECT root FROM codebases WHERE codebase=?", (key,)).fetchone()
            root = Path(rr[0]) if rr and rr[0] else None
        # Degree maps (importance) + the strongest neighbours for prompt context.
        from collections import defaultdict
        in_deg: dict = defaultdict(int)
        out_deg: dict = defaultdict(int)
        for src, dst in con.execute(
                "SELECT src,dst FROM edges WHERE codebase=? AND type!='co_change'", (key,)).fetchall():
            out_deg[src] += 1
            in_deg[dst] += 1
        roles = {f"{p}#{n}": _loads(lg).get("role", "") if lg else ""
                 for (p, n, lg) in con.execute(
                     "SELECT path,name,logic FROM nodes WHERE codebase=? AND kind!='file'", (key,)).fetchall()}
    finally:
        con.close()
    if not root:
        return {"nodes": 0, "skipped": "no root on disk"}

    def _imp(c):
        nid = f"{c[1]}#{c[2]}"
        return in_deg.get(nid, 0) * 2 + out_deg.get(nid, 0)
    chosen = sorted(cands, key=_imp, reverse=True)[:max_nodes]

    done = 0
    con = _db()
    try:
        for kind, path, name, sig, lineno in chosen:
            nid = f"{path}#{name}"
            snippet = _node_snippet(root, path, lineno, max_snippet)
            if not snippet.strip():
                continue
            role = roles.get(nid, "")
            rolepart = f", role: {role}" if role else ""
            # name a couple of callers/callees so 'why it matters' is concrete.
            rel = con.execute(
                "SELECT src FROM edges WHERE codebase=? AND dst=? AND type IN ('calls','imports_symbol','instantiates') LIMIT 3",
                (key, nid)).fetchall()
            callers = [r[0].split("#")[-1] for r in rel]
            relpart = f" Used by: {', '.join(callers)}." if callers else ""
            prompt = _SUMMARIZE_PROMPT.format(
                name=name, kind=kind, lang=(Path(path).suffix.lstrip(".") or "text"),
                sig=sig or "(none)", in_deg=in_deg.get(nid, 0), out_deg=out_deg.get(nid, 0),
                rolepart=rolepart, relpart=relpart, snippet=snippet)
            try:
                raw = await complete(prompt)
            except Exception:
                continue
            summary = " ".join((raw or "").strip().split())[:240]
            if not summary:
                continue
            con.execute("UPDATE nodes SET summary=? WHERE codebase=? AND kind=? AND path=? AND name=?",
                        (summary, key, kind, path, name))
            _refresh_node_fts(con, key, kind, path, name)
            done += 1
        con.commit()
    finally:
        con.close()
    return {"nodes": done, "remaining": max(0, len(cands) - done)}


# ── (D) semantic retrieval — embeddings, find code by MEANING not keywords ────
# Vectors are populated idle (embed_nodes) and queried with cosine (semantic_search).
# The embedder is INJECTED (embed: async (list[str]) -> list[list[float]]), so this
# is model-decoupled, testable, and language-agnostic — it embeds the node's text
# (name + signature + summary + role), whatever the language.

def _node_text(name: str, sig: str, summ: str, role: str) -> str:
    return " ".join(p for p in (name, sig, summ, role) if p).strip()


def _cosine(a: list, b: list) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    import math
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


async def embed_nodes(codebase: Optional[str] = None, *, embed=None, model: str = "",
                      max_nodes: int = 64, batch: int = 32, full: bool = False) -> dict:
    """Populate node embeddings for un-embedded symbols (idle, bounded, fans out).
    `embed(texts)->vectors` is injected. Most-central symbols first (graph degree).

    `model` identifies whatever produced `embed`'s vectors (the caller's BYOK role
    model id — embed_nodes itself never resolves models, same as infer_relations
    never resolves completions). A stored vector whose stamped model doesn't match
    is treated as UN-embedded, not reused: cosine similarity between vectors from
    two different embedders is meaningless, so a role switch must re-embed rather
    than silently mix old and new vectors in the same comparison.

    By default a call is a bounded TRICKLE (`max_nodes`, idle cycles fan out over
    time); `full=True` processes every un-embedded symbol in this one call — the
    on-demand "embed everything now" path, e.g. right after a model switch.
    """
    if embed is None:
        return {"embedded": 0, "skipped": "no embedder"}
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        have = {(p, n) for p, n, m in con.execute(
            "SELECT path,name,model FROM node_vec WHERE codebase=?", (key,)).fetchall()
            if m == model}
        cands = [r for r in con.execute(
            "SELECT path,name,signature,summary,logic FROM nodes "
            "WHERE codebase=? AND kind!='file'", (key,)).fetchall()
            if (r[0], r[1]) not in have]
        in_deg: dict = {}
        for (dst,) in con.execute("SELECT dst FROM edges WHERE codebase=? AND type!='co_change'", (key,)):
            in_deg[dst] = in_deg.get(dst, 0) + 1
    finally:
        con.close()
    if not cands:
        return {"embedded": 0, "skipped": "all embedded"}
    cands.sort(key=lambda r: in_deg.get(f"{r[0]}#{r[1]}", 0), reverse=True)
    all_cands = cands
    if not full:
        cands = cands[:max_nodes]
    done = 0
    con = _db()
    try:
        for i in range(0, len(cands), batch):
            chunk = cands[i:i + batch]
            texts = [_node_text(r[1], r[2] or "", r[3] or "",
                                (_loads(r[4]).get("role", "") if r[4] else "")) for r in chunk]
            try:
                vecs = await embed(texts)
            except Exception:
                continue
            for r, v in zip(chunk, vecs or []):
                if not v:
                    continue
                con.execute(
                    "INSERT OR REPLACE INTO node_vec(codebase,path,name,dim,vec,model) "
                    "VALUES(?,?,?,?,?,?)",
                    (key, r[0], r[1], len(v), json.dumps([round(float(x), 6) for x in v]), model))
                done += 1
        con.commit()
    finally:
        con.close()
    return {"embedded": done, "remaining": max(0, len(all_cands) - done)}


def _rank_by_vector(qv: list[float], codebase: Optional[str], model: str,
                    limit: int) -> list[dict]:
    """The scoring half of semantic search, shared by the async and sync
    entrypoints below — only how the QUERY vector is obtained differs between
    them; ranking stored vectors against it is identical either way."""
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        rows = con.execute(
            "SELECT v.path,v.name,v.vec,n.kind,n.signature,n.summary,n.lineno,n.logic "
            "FROM node_vec v JOIN nodes n ON n.codebase=v.codebase AND n.path=v.path AND n.name=v.name "
            "WHERE v.codebase=? AND v.model=?", (key, model)).fetchall()
    finally:
        con.close()
    scored = []
    for path, name, vec, kind, sig, summ, lineno, logic in rows:
        s = _cosine(qv, _loads(vec))
        if s > 0:
            scored.append((s, {"kind": kind, "path": path, "name": name, "signature": sig,
                               "summary": summ, "lineno": lineno, "logic": _loads(logic),
                               "score": round(s, 4)}))
    scored.sort(key=lambda x: -x[0])
    return [d for _s, d in scored[:limit]]


async def semantic_search(query: str, codebase: Optional[str] = None, *,
                          embed=None, model: str = "", limit: int = 12) -> list[dict]:
    """Rank indexed symbols by MEANING (cosine vs the query embedding). Returns the
    same dict shape as search_structure, plus a 'score'. Empty if no vectors yet.

    `model` must match whatever `embed_nodes` was called with — comparing the query
    vector against a DIFFERENT model's stored vectors is not a worse answer, it is a
    meaningless one (cosine similarity assumes the same embedding space on both
    sides). Filtering here, not just at write time, means a symbol that hasn't been
    re-embedded yet after a model switch is simply absent from results until it is,
    rather than silently scored against an incompatible vector.
    """
    if embed is None or not (query or "").strip():
        return []
    try:
        qv = (await embed([query]))[0]
    except Exception:
        return []
    return _rank_by_vector(qv, codebase, model, limit)


def semantic_search_sync(query: str, codebase: Optional[str] = None, *,
                         embed=None, model: str = "", limit: int = 12) -> list[dict]:
    """Synchronous twin of `semantic_search`, for a caller with no event loop of
    its own — the CLI and the stdio MCP server, where the agent-facing `search`
    tool's semantic fallback runs. `embed` is a plain `(texts) -> vectors`
    callable rather than an async one; everything else is identical, via
    `_rank_by_vector`."""
    if embed is None or not (query or "").strip():
        return []
    try:
        qv = embed([query])[0]
    except Exception:
        return []
    return _rank_by_vector(qv, codebase, model, limit)


def embedding_coverage(codebase: Optional[str] = None, model: str = "") -> dict:
    """How much of the codebase's symbols carry a CURRENT (matching `model`)
    embedding. Pure read — no model call. A vector stamped with a different (or
    no) model doesn't count as coverage, same reasoning as semantic_search's own
    filter: a stale-model vector isn't a worse answer, it's not an answer."""
    key, _ = _resolve_codebase(codebase)
    con = _db()
    try:
        total = con.execute(
            "SELECT COUNT(*) FROM nodes WHERE codebase=? AND kind!='file'", (key,)).fetchone()[0]
        done = con.execute(
            "SELECT COUNT(*) FROM node_vec v JOIN nodes n "
            "ON n.codebase=v.codebase AND n.path=v.path AND n.name=v.name "
            "WHERE v.codebase=? AND v.model=?", (key, model)).fetchone()[0]
    finally:
        con.close()
    return {"codebase": key, "model": model, "symbols_total": total, "symbols_done": done,
            "pct": round(100 * done / total, 1) if total else 0.0,
            "complete": total > 0 and done == total}


# ── tool surface (model consults by choice) ──────────────────────────────────

CODEWIKI_TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "codewiki_fetch",
        "description": (
            "Query Nexus's native index of the CURRENT codebase's structure — files, "
            "functions, classes, methods, with one-line summaries and signatures. Use "
            "this to locate or understand code FAST without grepping or reading whole "
            "files. Returns the most relevant symbols/files for the query."),
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "what to find, e.g. 'where tools are dispatched' or a symbol name"},
            "limit": {"type": "integer", "description": "max results (default 12)"},
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "codewiki_why",
        "description": (
            "Ask WHY the code is the way it is: returns the captured reasoning behind "
            "the commits/changes that touched a file, symbol, or topic — intent, what "
            "was tried, why it exists. This is history GitHub does not store. Use it to "
            "understand decisions before changing code."),
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "description": "a file path, symbol name, or topic, e.g. 'auth flow' or 'core/router.py'"},
            "limit": {"type": "integer", "description": "max records (default 8)"},
        }, "required": ["target"]}}},
    {"type": "function", "function": {
        "name": "codewiki_connections",
        "description": (
            "Impact analysis from Nexus's code ontology: given a file or symbol, "
            "return what it depends on and what depends ON it — imports/imported-by, "
            "inheritance, and CO-CHANGE coupling (files that change together in git, "
            "a hidden dependency static analysis misses). Use BEFORE changing code to "
            "see the blast radius, or to understand how a piece connects."),
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "description": "a file path or symbol name, e.g. 'core/router.py' or 'ModelRouter'"},
        }, "required": ["target"]}}},
    {"type": "function", "function": {
        "name": "codewiki_overview",
        "description": (
            "Get the codebase's STRUCTURAL CONSENSUS — its de-facto architecture, "
            "computed from the relationship graph (not opinion): the load-bearing "
            "core (what everything depends on), the subsystems it clusters into, and "
            "which files are foundations vs orchestrators. Call this FIRST to orient "
            "on an unfamiliar codebase before drilling into specific files."),
        "parameters": {"type": "object", "properties": {}}}},
]
CODEWIKI_TOOL_NAMES = {"codewiki_fetch", "codewiki_why", "codewiki_connections", "codewiki_overview"}


def _fmt_logic(lg: dict) -> str:
    """One compact line of a node's deterministic design logic, for the agent."""
    if not lg:
        return ""
    bits = []
    if lg.get("role"):
        bits.append(lg["role"])
    if lg.get("async"):
        bits.append("async")
    if lg.get("pure"):
        bits.append("pure (no side effects)")
    if lg.get("effects"):
        bits.append("effects: " + ", ".join(lg["effects"]))
    if lg.get("effects_transitive"):
        # the DEEP contract: what this ultimately touches through its call chain
        via = [e for e in lg["effects_transitive"] if e not in (lg.get("effects") or [])]
        if via:
            bits.append("touches via calls: " + ", ".join(via))
    if lg.get("raises"):
        bits.append("raises " + ", ".join(lg["raises"]))
    if lg.get("mutates_global"):
        bits.append("mutates global state")
    if lg.get("bases"):
        bits.append("extends " + ", ".join(lg["bases"]))
    if lg.get("n_methods"):
        bits.append(f"{lg['n_methods']} methods")
    if lg.get("state"):
        bits.append("state: " + ", ".join(lg["state"][:10]))
    return " · ".join(bits)


def extraction_note(codebase: Optional[str] = None) -> str:
    """Why a structural answer is empty — stated, when the reason is the LANGUAGE.

    An empty result used to be reported as a question ("Has this codebase been
    indexed yet?") or as a guess about the code ("isolated node, or imports only
    external libraries"). On a Go, Rust or Java repository all of those are
    wrong: it IS indexed, and its central file is not isolated. Codewiki simply
    does not parse that language into symbols yet, and every explanation it
    offered sent the reader to check something that was not the problem.

    The test is a comparison, not a tuned number: a codebase whose files were
    actually parsed has many symbols per file (requests: 690 over 47), while one
    that was only walked has fewer symbols than files (gin: 0 over 109). So
    `symbols < files` means the parser did not read these files, whatever the
    language turns out to be — nothing here enumerates them.

    It deliberately does NOT blame the language. Go, Rust, Java, C, C++, Ruby,
    JS and TS all have tree-sitter grammars here, and the one time this
    condition was seen in the wild the cause was environmental: the CLI shim ran
    `python -S`, which drops site-packages, so every grammar import failed and
    the extractor recorded the expected-degradation path. Naming the language as
    the culprit would have sent the reader to the one place that was not broken.

    Returns '' when extraction worked, because then an empty answer is a genuine
    no-match and inventing a caveat for it would be its own kind of misdirection.
    """
    try:
        key, _ = _resolve_codebase(codebase)
        con = _db()
        try:
            row = con.execute(
                "SELECT (SELECT COUNT(*) FROM nodes WHERE codebase=c.codebase AND kind='file'),"
                "       (SELECT COUNT(*) FROM nodes WHERE codebase=c.codebase AND kind!='file')"
                " FROM codebases c WHERE c.codebase=?", (key,)).fetchone()
            if not row:
                return ("This codebase is not in the index yet — run `novgraph index` "
                        "inside it once.")
            n_files, n_syms = int(row[0] or 0), int(row[1] or 0)
            if n_files and n_syms >= n_files:
                return ""                       # parsed fine; the miss is real
            exts = con.execute(
                "SELECT LOWER(SUBSTR(path, INSTR(path,'.')+1)) e, COUNT(*) c FROM nodes "
                "WHERE codebase=? AND kind='file' AND INSTR(path,'.')>0 "
                "GROUP BY e ORDER BY c DESC LIMIT 3", (key,)).fetchall()
        finally:
            con.close()
    except Exception:
        return ""
    langs = ", ".join(f".{e}" for e, _c in exts if e and len(e) <= 5) or "these files"
    return (f"Codewiki has not parsed this codebase into symbols: {n_files} files indexed, "
            f"{n_syms} symbols extracted (mostly {langs}) — so symbol search, imports, "
            f"calls and inheritance are unavailable here, while everything derived from "
            f"git still works: `why`, `recent`, and co-change coupling. This is usually a "
            f"missing parser rather than an unsupported language: run `novgraph index` "
            f"again and, if it stays empty, check that tree-sitter is importable "
            f"(`python -c \"import tree_sitter\"`).")


def _fmt_structure(items: list[dict], codebase: Optional[str] = None) -> str:
    if not items:
        note = extraction_note(codebase)
        return ("No matching code found in the codewiki index."
                + (f"\n{note}" if note else
                   " Nothing in this codebase's symbols matches that."))
    lines = []
    for it in items:
        loc = f"{it['path']}:{it['lineno']}" if it.get("lineno") else it["path"]
        head = it["signature"] or (it["name"] or it["path"])
        summ = f" — {it['summary']}" if it.get("summary") else ""
        lines.append(f"[{it['kind']}] {head}  ({loc}){summ}")
        logic = _fmt_logic(it.get("logic") or {})
        if logic:
            lines.append(f"    ↳ {logic}")
    return "\n".join(lines)


def _fmt_why(items: list[dict]) -> str:
    if not items:
        return "No recorded 'why' for that yet. (Indexed history is git-only until Nexus makes commits with captured reasoning.)"
    lines = []
    for w in items:
        when = time.strftime("%Y-%m-%d", time.localtime(w["ts"])) if w.get("ts") else ""
        num = f"#{w['seq']} " if w.get("seq") else ""
        lines.append(f"• {num}{w['commit']} ({when}, {w['source']}) — {w['why'] or w['subject']}")
        if w.get("intent"):
            lines.append(f"    intent: {w['intent']}")
        if w.get("reasoning"):
            lines.append(f"    reasoning: {w['reasoning'][:300]}")
        if w.get("files"):
            lines.append(f"    files: {', '.join(w['files'][:6])}")
        if w.get("affects"):
            lines.append(f"    affects (depends on these files): {', '.join(w['affects'][:8])}")
    return "\n".join(lines)


def _fmt_impact(res: dict, codebase: Optional[str] = None) -> str:
    """Render the tiers so a reader can tell a certainty from a probability.

    Merging them into one list of "things that might break" is what turns an
    impact tool into a linter nobody reads: the reader cannot tell the fact
    from the guess, so they discount both.
    """
    if not res.get("resolved"):
        note = extraction_note(codebase)
        return (f"No node matching '{res.get('target','')}' in the graph."
                + (f"\n{note}" if note else " Try `novgraph search`."))

    path = res.get("path") or res["resolved"]
    lines = [f"Impact of changing {path}:"]

    direct = res.get("direct") or []
    if direct:
        lines.append(f"  DEPENDS ON IT — {res['n_direct']} file(s). "
                     "Facts about the code as it stands, not predictions:")
        # No liveness mark on the path — the same rule the hosted renderer
        # follows, and it has to hold on both or the dashboard still shows it
        # through the `?local=` bridge. `vestigial` stays an INTERNAL signal:
        # it orders results and decides what is worth computing, and it is not
        # a verdict to print beside someone's file. The only evidence behind it
        # is that no scanned commit touched the file, which a shallow clone, a
        # squashed import and a stable file all produce identically.
        for d in direct:
            lines.append(f"    {d['path']} — via {', '.join(d['via'])}")
    else:
        lines.append("  DEPENDS ON IT — nothing. No file imports, calls or "
                     "inherits from this.")

    hist = res.get("history") or {}
    coupled = res.get("coupled") or []
    if not hist.get("sufficient"):
        lines.append(f"  CHANGES WITH IT — not computed: {hist.get('commits', 0)} commits "
                     f"of history is below the {_MIN_HISTORY_FOR_COUPLING} needed for "
                     "coupling to mean anything. A shallow clone or a squashed "
                     "import will look like this.")
    elif coupled:
        lines.append("  CHANGES WITH IT — history, so a tendency rather than a rule:")
        for c in coupled:
            of = f" of {c['of']}" if c.get("of") else ""
            hidden = " — NO import between them, so reading the code will not reveal this" \
                if c.get("hidden") else ""
            lines.append(f"    {c['path']} — together in {c['commits']}{of} commits{hidden}")
    else:
        lines.append("  CHANGES WITH IT — nothing in the recorded history.")

    if res.get("isolated"):
        lines.append("  Nothing depends on this and nothing changes with it. "
                     "As far as the graph knows, it is safe to change.")
    # The "has not been revised recently" NOTE is gone for the same reason: it
    # reads as a finding about the file when it is a statement about what this
    # graph happened to scan.
    return "\n".join(lines)


def _fmt_connections(res: dict, codebase: Optional[str] = None) -> str:
    if not res.get("resolved"):
        note = extraction_note(codebase)
        return (f"No node matching '{res.get('target','')}' in the codewiki ontology."
                + (f"\n{note}" if note else
                   " Check the path or name — `novgraph search` will find it."))
    node = res.get("node") or {}
    head = node.get("signature") or node.get("name") or node.get("path") or res["resolved"]
    lines = [f"Connections for {head}:"]
    # Liveness is NOT annotated onto these rows, which is why no vestigial_set
    # is loaded here any more. It stays an internal signal — it can order
    # results and steer what gets computed, but a dagger against someone's file
    # publishes a judgement the graph cannot support: "no scanned commit named
    # it" is equally true of a shallow clone, a squashed import, and a file
    # that is simply finished.
    # Curated phrasing for known groups; ANY other group (emergent/inferred type)
    # is shown under its own name — the vocabulary is not fixed here either.
    labels = {"called_by": "called by", "instantiated_by": "instantiated by",
              "imported_by": "imported by", "inherited_by": "inherited by",
              "contained_by": "defined in", "co_change": "changes together with (git coupling)"}
    groups = res.get("groups", {})
    any_edge = False
    for gk, rows in groups.items():
        if not rows:
            continue
        any_edge = True
        label = labels.get(gk, gk.replace("_", " "))
        items = ", ".join((r["name"] or r["path"]) +
                          (f" (x{r['weight']})" if gk == "co_change" and r.get("weight", 0) > 1 else "")
                          for r in rows[:12])
        lines.append(f"  {label}: {items}")
        # Lead with one fundamental description so the model gets the MEANING/effect.
        if rows[0].get("description"):
            lines.append(f"      ↳ {rows[0]['description']}")
    if not any_edge:
        # Do not GUESS at the cause. "Isolated node, or imports only external
        # libraries" was asserted about files like gin.go — the centre of its
        # framework — when the real reason was that its language is never parsed
        # into edges at all.
        note = extraction_note(codebase)
        lines.append("  " + (note or "(no recorded relationships — nothing in this codebase "
                                     "imports, calls, inherits from or changes with it)"))
    return "\n".join(lines)


def _fmt_update(u: dict, max_diff_lines: int = 120) -> str:
    """The full accountability record for one update, as text an agent can read."""
    if not u.get("found"):
        return (f"No update matching '{u.get('ref','')}' in this codebase's memory. "
                "Use a number (#42), a commit sha, or `novgraph recent` to list them.")
    when = time.strftime("%Y-%m-%d", time.localtime(u["ts"])) if u.get("ts") else ""
    L = [f"Update #{u.get('seq')} · {u['commit']} · {when} · {u.get('author','')} "
         f"· source={u.get('source','')}",
         f"  {u.get('why') or u.get('subject','')}"]
    if u.get("intent"):
        L.append(f"  intent: {u['intent']}")
    if u.get("reasoning"):
        L.append(f"  reasoning: {u['reasoning']}")
    L.append("")
    L.append(f"Changed {len(u.get('stats') or u.get('files') or [])} file(s), "
             f"+{u.get('insertions', 0)}/-{u.get('deletions', 0)}:")
    for s in (u.get("stats") or []):
        L.append(f"  {s['path']}  +{s['insertions']}/-{s['deletions']}")
    if not u.get("stats"):
        for f in (u.get("files") or []):
            L.append(f"  {f}")
    if u.get("affects"):
        L.append("")
        L.append("Blast radius (depends on the changed files — could be affected):")
        L.append("  " + ", ".join(u["affects"][:20]))
    if u.get("related"):
        L.append("")
        L.append("Same files changed in:")
        for r in u["related"][:6]:
            L.append(f"  #{r['seq']} {r['commit']} — {(r['subject'] or '')[:70]}  [{r['file']}]")
    nav = []
    if u.get("prev_seq"):
        nav.append(f"previous: #{u['prev_seq']}")
    if u.get("next_seq"):
        nav.append(f"next: #{u['next_seq']}")
    if nav:
        L.append("")
        L.append("Timeline: " + " · ".join(nav))
    if u.get("diff"):
        lines = u["diff"].split("\n")
        L.append("")
        L.append(f"Diff ({'truncated, ' if u.get('diff_truncated') else ''}"
                 f"showing up to {max_diff_lines} lines):")
        L.extend("  " + ln for ln in lines[:max_diff_lines])
        if len(lines) > max_diff_lines:
            L.append(f"  … {len(lines) - max_diff_lines} more lines")
    return "\n".join(L)


def _fmt_consensus(c: dict) -> str:
    if not c.get("hubs") and not c.get("subsystems"):
        note = extraction_note(c.get("codebase"))
        return note or ("No structural consensus yet — nothing in this codebase imports "
                        "or calls anything else in it.")
    L = [f"Codebase structure ({c['n_files']} files, {c['n_dep_edges']} dependency links, "
         f"{c.get('n_components', 0)} subsystems):", ""]
    # EVERY heading below ranks by dependency. With no dependency edges there is
    # nothing to rank, and printing the list anyway asserted an architecture that
    # had not been measured: on a Go repo it named `.gitignore` and several
    # commits as "load-bearing core — change these carefully", each annotated
    # "depended-on by 0". Say what is actually known instead.
    if not c.get("n_dep_edges"):
        note = extraction_note(c.get("codebase"))
        if note:
            L.append(note)
            L.append("")
        if c.get("subsystems"):
            L.append("What can still be seen — files that change together (from git history):")
            for s in c["subsystems"][:8]:
                L.append(f"  • {s['name']} — {s['size']} files, centred on {s['hub']}")
        return "\n".join(L)
    if c.get("hubs"):
        L.append("Load-bearing core (most depended-on — change these carefully):")
        for h in c["hubs"][:8]:
            L.append(f"  • {h['path']}  (depended-on by {h['in_deg']}, depends on {h['out_deg']})")
        L.append("")
    if c.get("subsystems"):
        L.append("Subsystems (de-facto modules, by how the code actually clusters):")
        for s in c["subsystems"][:8]:
            L.append(f"  • {s['name']} — {s['size']} files, centered on {s['hub']}")
        L.append("")
    if c.get("orchestrators"):
        L.append("Orchestrators (depend on the most — entry points / coordinators):")
        L.append("  " + ", ".join(o["path"] for o in c["orchestrators"][:6]))
    if c.get("layers"):
        L.append("")
        L.append("Layering (L0 = foundations that depend on nothing internal; each layer builds on the ones below):")
        for lay in c["layers"][:6]:
            L.append(f"  L{lay['level']}: {lay['n']} files — " + ", ".join(lay["files"][:4]) +
                     (" …" if lay["n"] > 4 else ""))
    if c.get("cycles"):
        L.append("")
        L.append("Circular dependencies (architectural knots — change any member and the whole ring is in play):")
        for cy in c["cycles"][:5]:
            L.append(f"  • {cy['size']} files: " + " ↔ ".join(cy["files"][:6]) +
                     (" …" if cy["size"] > 6 else ""))
    return "\n".join(L)


async def dispatch_codewiki(name: str, args: dict[str, Any]) -> str:
    # Either prefix resolves: a caller that listed tools before the rename is
    # still holding novgraph_'s predecessor.
    verb = name.removeprefix("novgraph_").removeprefix("codewiki_")
    if verb == "overview":
        return _fmt_consensus(get_consensus())
    if verb == "fetch":
        q = str(args.get("query", "")).strip()
        if not q:
            return f"ERROR: {name} missing required argument 'query'"
        return _fmt_structure(search_structure(q, limit=int(args.get("limit", 12))))
    if verb == "why":
        t = str(args.get("target", "")).strip()
        if not t:
            return f"ERROR: {name} missing required argument 'target'"
        return _fmt_why(search_why(t, limit=int(args.get("limit", 8))))
    if verb == "connections":
        t = str(args.get("target", "")).strip()
        if not t:
            return f"ERROR: {name} missing required argument 'target'"
        return _fmt_connections(get_connections(t))
    return f"ERROR: unknown Novayagraph tool '{name}'"

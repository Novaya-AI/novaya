"""Local mode: the Novayagraph engine runs in this process.

No account, no key, no network. The graph lives in SQLite on this machine
(~/.codewiki/codewiki.db, or $CODEWIKI_HOME), built from the repository's own
files and git history. Every read first brings the graph up to git HEAD, which
is a no-op when HEAD has not moved, so answers never trail the checkout's
commits.

The transport routes here when the "key" is LOCAL_KEY, so every command and the
MCP server work unchanged: they ask the same two questions (the catalog, a tool
call) and get the same response shapes the hosted API returns.
"""
from __future__ import annotations

import io
import contextlib
import os
import subprocess
import sys
import warnings
from pathlib import Path

from . import __version__

LOCAL_KEY = "local"
NAME = "local engine"

GUIDANCE = """\
# Novayagraph rules

How this repository's agents use Novayagraph. Read before non-trivial work.

## What it is

A knowledge graph of this codebase, built and queried on this machine. It holds
four things that cannot be re-derived by reading files:

- **Structure** -- symbols, imports, calls and inheritance.
- **The why-feed** -- the recorded intent behind commits. Git stores what
  changed; this stores why, and what was traded away.
- **Co-change** -- files that historically change together with no static link.
  The highest-value edge in the graph, because it is invisible in the code.
- **Architecture** -- computed hubs, subsystems, layering, dependency cycles.

## Novayagraph first, grep alongside

| You are about to... | Call Novayagraph first |
| --- | --- |
| Start any non-trivial task | `novgraph summary` |
| Grep for a NAME -- a constant, function, class, file | `novgraph search "<name>"` |
| Open a file to understand it | `novgraph why <path>` |
| Change a file | `novgraph connections <path>`, then `novgraph impact <path>` |
| Debug a regression | `novgraph recent` |
| Commit a real decision | `novgraph record-why "<what and why>"` |

Grep stays the tool for text that is NOT a name, and for uncommitted code. Skip
Novayagraph only for trivial edits.

## The rule that keeps it honest

The graph follows git HEAD: every query first catches it up with new commits.
Uncommitted edits are not in it -- read the working tree for those. When the two
disagree, the working tree wins on facts and the graph still wins on reasons.

## Write the why back

`novgraph record-why` after a commit that involved a real decision. A graph
nobody writes to is a snapshot; the reasoning it holds is the only part no tool
can recover later.

## When it does not answer

If this repository is not indexed, run `novgraph index` inside it.
`novgraph doctor` checks the whole setup.
"""


class EngineMissing(RuntimeError):
    pass


def enabled() -> bool:
    """Local unless the user explicitly asked for the hosted API."""
    return (os.environ.get("NOVGRAPH_MODE") or "").strip().lower() != "hosted"


def engine_path() -> Path | None:
    """The directory that holds the `core` engine package.

    An installed wheel carries it under novaya/_engine; a source checkout has
    it beside novaya/.
    """
    here = Path(__file__).resolve().parent
    for candidate in (here / "_engine", here.parent):
        if (candidate / "core" / "novgraph.py").is_file():
            return candidate
    return None


_loaded = None


def _engine():
    """(tools, novgraph) modules, imported once."""
    global _loaded
    if _loaded is not None:
        return _loaded
    where = engine_path()
    if where is None:
        raise EngineMissing("the Novayagraph engine is not installed with this client")
    if str(where) not in sys.path:
        sys.path.insert(0, str(where))
    # The engine prints progress while indexing; stdout belongs to MCP JSON-RPC.
    with contextlib.redirect_stdout(io.StringIO()):
        from core import novgraph as cw
        from core import novgraph_tools as tools
    _loaded = (tools, cw)
    return _loaded


def _quiet(fn, *a, **kw):
    """Run engine code with nothing reaching stdout, which belongs to MCP, and
    without the repository's own SyntaxWarnings surfacing while it is parsed."""
    with contextlib.redirect_stdout(io.StringIO()), warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return fn(*a, **kw)


def catalog() -> dict:
    tools, _ = _engine()
    return {
        "tools": tools.openai_tools(include_extended=True),
        "guidance": GUIDANCE,
        "service": {"catalog_version": "local-" + __version__,
                    "client_latest": "", "client_min": ""},
    }


def _origin(root: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def codebases() -> list[dict]:
    _, cw = _engine()
    rows = []
    for cb in cw.list_codebases():
        key = cb["codebase"]
        rows.append({"codebase": key, "name": key,
                     "display": cb.get("display") or Path(key).name,
                     "files": cb.get("n_files") or 0,
                     "symbols": cb.get("n_symbols") or 0,
                     "origin_url": _origin(Path(key)) if Path(key).is_dir() else ""})
    return rows


def key_for(root: Path) -> str:
    _, cw = _engine()
    return cw._codebase_key(root)


def is_indexed(root: Path) -> bool:
    _, cw = _engine()
    return cw._codebase_exists(cw._codebase_key(root))


def index(root: Path) -> dict:
    """Index (or re-index) a repository. Returns the engine's report text and key."""
    tools, cw = _engine()
    text = _quiet(tools.call, "index", {"root": str(root)}, launch_dir=root)
    return {"codebase": cw._codebase_key(root), "text": text}


def _catch_up(codebase: str, launch_dir: Path) -> None:
    """Bring the graph to git HEAD before answering. Never fails the call."""
    _, cw = _engine()
    try:
        key, root = cw._resolve_codebase(codebase or None)
        if not cw._codebase_exists(key):
            return
        root = Path(root or key)
        if (root / ".git").exists():
            _quiet(cw.sync_codebase, root)
    except Exception:
        pass


def call(name: str, args: dict | None = None, launch_dir: Path | None = None) -> dict:
    tools, cw = _engine()
    launch_dir = Path(launch_dir or Path.cwd())
    cw.set_active_root(launch_dir)
    spec = tools.get(name)
    if spec is None:
        raise LookupError(f"'{name}' is not a local Novayagraph tool. "
                          "Run `novgraph --help` for the list.")
    args = dict(args or {})
    if spec.effect == "read":
        _catch_up(str(args.get("codebase") or ""), launch_dir)
    text = _quiet(tools.call, spec.name, args, launch_dir=launch_dir)
    result = {"text": text}
    if spec.name == "codebases":
        result["codebases"] = codebases()
    return result


def request(method: str, path: str, payload: dict | None = None) -> dict:
    """The hosted API's routes, answered in-process."""
    from .transport import ApiError
    route = path.split("?", 1)[0]
    try:
        if method == "GET" and route == "/v1/tools":
            return catalog()
        if method == "POST" and route.startswith("/v1/tools/"):
            return call(route[len("/v1/tools/"):], payload or {})
    except EngineMissing as exc:
        raise ApiError(0, str(exc))
    except LookupError as exc:
        raise ApiError(404, str(exc))
    raise ApiError(404, f"{method} {route} is a hosted-only route; local mode "
                        "does not serve it")

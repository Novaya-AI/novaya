"""
Codewiki bridge core — ONE implementation behind every external-agent surface:
the native `codewiki` CLI (cli/codewiki_cli.py, the primary connection for
Claude Code / Codex / any agent with a shell) and the MCP fallback server
(mcp_servers/novgraph_server.py, for clients that only speak MCP).

Everything here is launch-dir aware: an agent invokes these from WHATEVER repo
it is working in, and the bridge resolves that repo against the codewiki index
STRICTLY — an unindexed repo gets an onboarding hint (run `novgraph index`),
never core.novgraph's silent active-workspace fallback, which would serve the
wrong project's memory to an external agent.

Read paths reuse core.novgraph's tested formatters. The one write path,
record_why_for_commit, is the write-back loop that makes the connection
native rather than a data source: the agent deposits its intent/reasoning at
commit time (source='nexus'), so work done in Claude Code or Codex ENRICHES
the living memory every other session draws from.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

from core import novgraph as cw  # noqa: E402
# (cw._DB_PATH is user-level and absolute — ~/.codewiki — so every surface
# works no matter which repo it was launched from; no re-anchoring needed.)


# ── strict codebase resolution ──────────────────────────────────────────────

def git_toplevel(path: Path | str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None


def _indexed() -> list[dict]:
    try:
        return cw.list_codebases()
    except Exception:
        return []


def launch_key(launch_dir: Path | str | None = None) -> str | None:
    """The codebase key implied by where the agent is working."""
    env = os.getenv("CODEWIKI_CODEBASE", "").strip()
    if env:
        return env
    top = git_toplevel(Path(launch_dir) if launch_dir else Path.cwd())
    return cw._codebase_key(top) if top else None


def resolve(codebase: str | None, launch_dir: Path | str | None = None) -> str:
    """Map an explicit codebase arg (or the launch repo) to an INDEXED key.
    Raises LookupError with an onboarding message instead of guessing."""
    cbs = _indexed()
    want = (codebase or "").strip() or launch_key(launch_dir)
    if want:
        for c in cbs:
            key = c.get("codebase", "")
            if want in (key, c.get("display", "")) or want == Path(key).name:
                return key
    # Display names repeat across roots (a dozen scratch repos all called
    # "jsdemo"), so the raw join printed the same three names twenty times and
    # buried the instruction underneath. An error nobody can read is an error
    # that does not help: dedupe, keep insertion order, and cap the list.
    names, seen = [], set()
    for c in cbs:
        name = c.get("display") or Path(c["codebase"]).name
        if name not in seen:
            seen.add(name)
            names.append(name)
    known = ", ".join(names[:12]) or "(none yet)"
    if len(names) > 12:
        known += f", … +{len(names) - 12} more"
    where = want or str(launch_dir or Path.cwd())
    raise LookupError(
        f"'{where}' is not in the codewiki index. Indexed codebases: {known}. "
        "Run `novgraph index` (indexes the current repo, read-only, seconds) "
        "or pass --codebase <name> to target an indexed one.")



def _stale_note(key: str) -> str:
    """A one-line staleness banner, or ''. Prepended to the answers where a
    silently-outdated result actually misleads — structure and history queries.
    The consumer cannot tell a stale answer from a fresh one, so we say it."""
    try:
        st = cw.index_staleness(key)
        # Every stale-able query passes through here, which makes it the one
        # place that both notices drift and can do something about it. Kick the
        # (debounced, background) rebuild and answer immediately — the agent is
        # never made to wait for it.
        refreshing = cw.request_refresh(key) if st.get("stale") else False
        line = cw.describe_staleness(st, refreshing=refreshing)
        return (line + "\n") if line else ""
    except Exception:
        return ""


_SYNC_TTL_SECONDS = 30.0


def _sync_quiet(key: str) -> None:
    """Bring the why-feed up to git HEAD — throttled so agent bursts stay fast.
    sync_codebase is already a no-op when HEAD hasn't moved, but proving that
    costs a git subprocess (~100ms+ on Windows); a marker file lets repeat
    queries within the TTL skip even that. Commits land within 30s worst-case,
    and `novgraph recent` right after your own commit still sees it because
    the commit itself is newer than the marker's window in practice."""
    import hashlib
    import time
    try:
        marker = (cw._DB_PATH.parent / "codewiki_sync"
                  / hashlib.sha1(key.encode("utf-8")).hexdigest()[:16])
        if marker.exists() and (time.time() - marker.stat().st_mtime) < _SYNC_TTL_SECONDS:
            return
        cw.sync_codebase(key)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except Exception:
        pass


# ── read surface (reusing core.novgraph's tested formatters) ────────────────

def overview(codebase: str = "", launch_dir: Path | str | None = None) -> str:
    key = resolve(codebase, launch_dir)
    return _stale_note(key) + cw._fmt_consensus(cw.get_consensus(codebase=key))


def search(query: str, limit: int = 12, codebase: str = "",
           launch_dir: Path | str | None = None) -> str:
    key = resolve(codebase, launch_dir)
    return _stale_note(key) + cw._fmt_structure(
        cw.search_structure(query, codebase=key, limit=max(1, int(limit))), codebase=key)


def why(target: str, limit: int = 8, codebase: str = "",
        launch_dir: Path | str | None = None, precision: str = "medium") -> str:
    key = resolve(codebase, launch_dir)
    _sync_quiet(key)
    rows = cw.search_why(target, codebase=key, limit=max(1, int(limit)), precision=precision)
    if not rows and precision == "precise":
        # Distinguish "nothing recorded at all" (the generic _fmt_why message,
        # correct as-is) from "touches exist, none reasoned" — collapsing them
        # would say "no info" about a file that has plenty, just not
        # substantive by this filter. One extra cheap lookup, medium precision,
        # limit=1 — just to tell which empty this is.
        if cw.search_why(target, codebase=key, limit=1, precision="medium"):
            return (f"No entries with substantively recorded reasoning for '{target}' — "
                    "touches exist but are plain git backfill. Try precision=general "
                    "for the full history.")
    return cw._fmt_why(rows)


def recent(limit: int = 10, codebase: str = "",
           launch_dir: Path | str | None = None) -> str:
    key = resolve(codebase, launch_dir)
    _sync_quiet(key)
    feed = cw.get_why_feed(codebase=key, limit=max(1, int(limit)))
    parts = [cw._fmt_why(feed)]
    wt = _working(key)
    if wt:
        parts.append("")
        parts.append(wt)
    return "\n".join(parts)


def update(ref: str, codebase: str = "", launch_dir: Path | str | None = None) -> str:
    """Full accountability for ONE change: the recorded why, the real diff, the
    blast radius, and the other updates that touched the same files."""
    key = resolve(codebase, launch_dir)
    _sync_quiet(key)
    res = cw.get_update(ref, codebase=key)
    if not res.get("found"):
        res = {**res, "ref": ref}
    return cw._fmt_update(res)


def connections(target: str, codebase: str = "",
                launch_dir: Path | str | None = None) -> str:
    key = resolve(codebase, launch_dir)
    return _stale_note(key) + cw._fmt_connections(
        cw.get_connections(target, codebase=key), codebase=key)


def impact(target: str, codebase: str = "",
           launch_dir: Path | str | None = None) -> str:
    """The blast radius, separated by how much the evidence is worth.

    `connections` answers "what is related to this" and groups by relationship.
    This answers "what can my change reach", and keeps a certainty (something
    imports it) apart from a tendency (it has historically moved with something
    else) — because merging them is what makes a warning ignorable.
    """
    key = resolve(codebase, launch_dir)
    return _stale_note(key) + cw._fmt_impact(
        cw.impact(target, codebase=key), codebase=key)


def graph(focus: str = "", depth: int = 1, codebase: str = "",
          launch_dir: Path | str | None = None) -> str:
    key = resolve(codebase, launch_dir)
    g = cw.get_graph(codebase=key, focus=focus.strip() or None,
                     depth=max(1, int(depth)))
    if focus and not g.get("resolved"):
        return (f"No node matching '{focus}' in the graph. Try `novgraph search` "
                "to find the exact file/symbol name first.")
    nodes, edges = g.get("nodes", []), g.get("edges", [])
    if not edges:
        note = cw.extraction_note(key)
        return note or "No relationships recorded yet for that scope."
    disp = {n["id"]: (n.get("name") or n.get("path") or n["id"]) for n in nodes}
    head = (f"Neighbourhood of {g['resolved']} (depth {depth})" if g.get("resolved")
            else "File-level architecture overview")
    lines = [f"{head}: {len(nodes)} nodes, {len(edges)} edges", ""]
    by_type: dict[str, list] = {}
    for e in edges:
        by_type.setdefault(e["type"], []).append(e)
    budget = 90
    for t, es in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        es.sort(key=lambda e: -(e.get("weight") or 0))
        shown = es[: max(3, budget // max(1, len(by_type)))]
        lines.append(f"{t} ({len(es)}):")
        for e in shown:
            w = f" x{e['weight']}" if t == "co_change" and (e.get("weight") or 0) > 1 else ""
            src_tag = " [inferred]" if e.get("source") == "inferred" else ""
            lines.append(f"  {disp.get(e['src'], e['src'])} → {disp.get(e['dst'], e['dst'])}{w}{src_tag}")
        if len(es) > len(shown):
            lines.append(f"  … {len(es) - len(shown)} more")
    return "\n".join(lines)


def ontology(codebase: str = "", launch_dir: Path | str | None = None) -> str:
    """The DISCOVERED relationship schema plus how much of it is trustworthy
    right now. Two cw.* calls, not one — get_ontology (the schema: what kinds
    of nodes/relations exist, with provenance) and ontology_coverage (whether
    the LLM inference pass has actually looked at the codebase's CURRENT
    content, or is running against a stale/partial sweep) — so this reads the
    inferred-edges layer the same way a human would want to before trusting
    `connections`/`graph`'s [inferred] tags."""
    key = resolve(codebase, launch_dir)
    onto = cw.get_ontology(codebase=key)
    cov = cw.ontology_coverage(codebase=key)
    kinds, rels = onto.get("node_kinds", []), onto.get("relations", [])
    if not kinds and not rels:
        note = cw.extraction_note(key)
        return note or "No structure indexed yet for this codebase."
    lines = ["Node kinds:"]
    for k in kinds:
        lines.append(f"  {k['kind']}: {k['count']}")
    lines.append("")
    lines.append("Relation types (source):")
    for r in rels:
        lines.append(f"  {r['type']} ({r['source']}): {r['count']}")
    lines.append("")
    if cov.get("files_total"):
        status = "complete" if cov.get("complete") else "stale — inference pass has not caught up"
        lines.append(f"Inference coverage: {cov['files_done']}/{cov['files_total']} files "
                     f"({cov['pct']}%) — {status}")
    else:
        lines.append("Inference coverage: no symbol-bearing files to cover yet.")
    return _stale_note(key) + "\n".join(lines)


def _working(key: str) -> str:
    wt = cw.working_tree(key)
    if not wt.get("dirty"):
        return ""
    lines = [f"IN PROGRESS (uncommitted): {wt['files']} files, "
             f"+{wt.get('insertions', 0)}/-{wt.get('deletions', 0)}"]
    for f in wt.get("top", []):
        lines.append(f"  {f['path']} +{f['insertions']}/-{f['deletions']}")
    if wt.get("untracked_files"):
        more = wt.get("untracked_truncated", 0)
        suffix = f", … +{more} more new file{'s' if more != 1 else ''}" if more else ""
        lines.append("  new: " + ", ".join(wt["untracked_files"]) + suffix)
    shown = len(wt.get("top", [])) + wt.get("untracked_shown", 0)
    hidden = wt.get("files", 0) - shown
    if hidden > 0:
        lines.append(f"  ({hidden} more changed file{'s' if hidden != 1 else ''} "
                     f"not listed — `git status` for the full set)")
    return "\n".join(lines)


def working(codebase: str = "", launch_dir: Path | str | None = None) -> str:
    key = resolve(codebase, launch_dir)
    return _working(key) or "Working tree is clean — nothing uncommitted."


def index(root: str = "", launch_dir: Path | str | None = None) -> str:
    base = Path(launch_dir) if launch_dir else Path.cwd()
    target = (root or "").strip() or git_toplevel(base) or str(base)
    rep = cw.index_codebase(target)
    wf = cw.backfill_whys(target)
    lines = [f"Indexed {rep.get('codebase', target)}: {rep.get('files', 0)} files, "
             f"{rep.get('symbols', 0)} symbols; why-feed backfilled "
             f"{wf.get('added', 0)} commits."]
    d = rep.get("diff") or {}
    changed = (d.get("added_files_total", 0) + d.get("changed_files_total", 0)
               + d.get("removed_files_total", 0))
    if changed:
        lines.append(f"Structure diff: {changed} files changed "
                     f"(+{d.get('added_total', 0)} / -{d.get('removed_total', 0)} symbols).")
    try:
        cov = cw.ontology_coverage(rep.get("codebase", target))
        if cov.get("files_total"):
            lines.append(f"Ontology: {cov['files_done']}/{cov['files_total']} files covered "
                         f"({cov['pct']}%){' — stale' if cov.get('stale') else ''}.")
    except Exception:
        pass
    return "\n".join(lines)


def codebases(launch_dir: Path | str | None = None) -> str:
    cbs = _indexed()
    if not cbs:
        return "No codebases indexed yet. Run `novgraph index` inside a repo."
    current = None
    try:
        current = resolve(None, launch_dir)
    except LookupError:
        pass
    lines = ["Indexed codebases (pass --codebase <name> to target one):"]
    for c in cbs:
        name = c.get("display") or Path(c["codebase"]).name
        cur = "  ← current repo" if c["codebase"] == current else ""
        lines.append(f"  {name}: {c.get('n_files', 0)} files, "
                     f"{c.get('n_symbols', 0)} symbols  ({c['codebase']}){cur}")
    return "\n".join(lines)


# ── write-back: the loop that makes the connection native ───────────────────

def record_why_for_commit(why_text: str, intent: str = "", reasoning: str = "",
                          commit: str = "HEAD",
                          launch_dir: Path | str | None = None) -> str:
    """Attach the agent's REASONING to a commit it just made. This is what git
    cannot store and what backfill can only approximate from the message: the
    actual intent from the session that produced the change."""
    if not (why_text or "").strip():
        raise ValueError("record-why needs the why text (what this change was for).")
    key = resolve(None, launch_dir)   # memory must land in the right codebase

    def _git(*args) -> str:
        r = subprocess.run(["git", "-C", key, *args], capture_output=True,
                           text=True, timeout=15, encoding="utf-8", errors="replace")
        return r.stdout.strip() if r.returncode == 0 else ""

    full = _git("rev-parse", commit)
    if not full:
        raise ValueError(f"'{commit}' is not a commit in {key}.")
    subject = _git("show", "-s", "--format=%s", full)
    files = [f for f in _git("show", "--name-only", "--format=", full).splitlines() if f]
    try:
        affects = cw.compute_affects(files, codebase=key)
    except Exception:
        affects = []
    # Full hash: the git backfill keys rows on %H, so recording on the same id
    # UPGRADES the plain git row into a reasoned 'nexus' row instead of duping.
    cw.record_why(full, intent=intent, reasoning=reasoning, why=why_text.strip(),
                  files=files, affects=affects, subject=subject, root=key)
    return (f"Recorded why for {full[:10]} (\"{subject}\") — {len(files)} file(s), "
            f"{len(affects)} affected. It is now part of this codebase's memory.")


def summary(codebase: str = "", launch_dir: Path | str | None = None,
            refresh: bool = False) -> str:
    """The whole codebase in words — the page a human and an agent both read
    first. Served from store; regenerated when asked or when the code has moved
    past what the stored text describes."""
    key = resolve(codebase, launch_dir)
    from core import novgraph_summary as cs
    saved = cs.read(key)
    # A summary goes stale because the GRAPH underneath it did, so repair that
    # first — and before composing, so the rendered text reports the rebuild
    # that is running rather than advising a command the agent does not need.
    # Every other stale-able query self-heals (see `_stale_note`); this one was
    # the exception, and it is the one an agent reads first.
    refreshing = False
    try:
        if saved.get("stale") and cw.index_staleness(key).get("stale"):
            refreshing = cw.request_refresh(key)
    except Exception:
        pass
    if refresh or not saved.get("exists") or saved.get("stale"):
        import asyncio
        try:
            # No router here: the CLI composes the derived prose, and `compose`
            # declines to overwrite written prose with it unless asked outright.
            res = asyncio.run(cs.compose(key, explicit=refresh))
            saved = {"text": res["text"], "source": res["source"],
                     "stale": res.get("stale", False)}
        except Exception:
            pass
    text = saved.get("text") or ""
    if not text:
        return ("No summary yet — run `novgraph index` first, then "
                "`novgraph summary`.")
    note = ""
    if saved.get("stale"):
        note = ("\n\n(This summary predates the current code — refreshing the index now;"
                " re-run `novgraph summary` shortly.)" if refreshing else
                "\n\n(This summary predates the current code — `novgraph summary --refresh`.)")
    return text + note

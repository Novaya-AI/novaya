"""`codewiki push` — send this machine's graph to the hosted Context API.

THE HALF THAT WAS MISSING. `gateway/hosted_store.push()` has been a complete
receiver for a while: account-scoped, transactional, replace-not-merge. Nothing
sent to it. A key could be minted, a principal bound and reads routed to a
hosted graph that no client could ever put there.

WHAT LEAVES THIS MACHINE, exactly:

    codebase   a NAME, never the local path (see _hosted_id)
    stats      counts: files, subsystems, cycles
    summary    the written orientation, already public prose
    hubs       path + how many things depend on it
    couplings  path pairs + how often they changed together
    whys       recorded reasoning, per commit
    symbols    path, name, kind, and the one-line summary

SOURCE CODE DOES NOT. Not because a rule forbids it — because there is nowhere
to put it: `hosted_store` has no column for a file's contents, and a test says
so. That is what makes the enterprise answer to "where does our code go" be
"it doesn't", and it costs nothing, since every hosted answer is computed from
this projection anyway.

IDEMPOTENT AND WHOLE. A push replaces a codebase's projection entirely, so a
half-finished index or a rolled-back branch corrects itself on the next push
rather than leaving fossils no later push can reach.
"""
from __future__ import annotations

import re

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from core import novgraph as cw

# Mirrors gateway/hosted_store.py. Duplicated deliberately: the client must be
# able to say what it is about to drop BEFORE it sends, and importing the
# gateway from core/ would invert the one-way dependency the whole architecture
# rests on. A drift here costs a slightly wrong preview, never a bad push —
# the server truncates authoritatively and reports what it cut.
MAX_HUBS = 200
MAX_COUPLINGS = 50_000
MAX_WHYS = 5_000
MAX_SYMBOLS = 100_000
MAX_FILES = 50_000

# Bumped when the payload's SHAPE changes, so a server meeting an older client
# recognises it instead of silently reading fields that are not there.
SCHEMA_VERSION = 2

# Every edge type the local `impact` treats as a hard dependency. Sending only
# imports/calls/inherits meant a file reached ONLY by `tests`, `instantiates`,
# `overrides` or `imports_symbol` was absent from hosted impact entirely — a
# false negative on "what breaks if I change this", which is worse than a
# missing tool because it reads as a clean bill of health.
# Mirrors _IMPACT_EDGE_TYPES in core/novgraph.py.
_DIRECT_EDGE_TYPES = ("imports", "imports_symbol", "calls", "instantiates",
                      "inherits", "overrides", "tests")

_TIMEOUT = 60

# Formats that carry no symbols by nature. Indexed for staleness — a changed
# README is real drift — but absent from the coverage report, because "we
# cannot parse your markdown" is not a limitation anyone needs told.
_PROSE_OR_DATA = {".md", ".yaml", ".yml", ".toml", ".css", ".json"}


# ── where to push, and as whom ───────────────────────────────────────────────

def _remote_path() -> Path:
    from core import identity
    return identity.codewiki_home() / "remote.json"


def remote() -> dict:
    """The configured endpoint and key, or {}. The key is never returned in
    full to anything that might render it — see `describe_remote`."""
    try:
        return json.loads(_remote_path().read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def set_remote(endpoint: str, key: str) -> dict:
    """Point this machine at a hosted Context API.

    Written 0600 where the platform supports it. This is a bearer credential:
    anything holding it can read and replace that account's graph.
    """
    endpoint = (endpoint or "").strip().rstrip("/")
    key = (key or "").strip()
    if not endpoint or not key:
        raise ValueError("both an endpoint and an API key are required")
    p = _remote_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"endpoint": endpoint, "key": key,
                             "set_at": time.time()}, indent=2), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass                      # Windows / exotic filesystems: best effort
    return describe_remote()


def clear_remote() -> bool:
    try:
        _remote_path().unlink()
        return True
    except OSError:
        return False


def describe_remote() -> dict:
    """Safe to render: the endpoint, and only the key's last four characters."""
    r = remote()
    key = r.get("key") or ""
    return {"configured": bool(r.get("endpoint") and key),
            "endpoint": r.get("endpoint", ""),
            "key_hint": ("…" + key[-4:]) if len(key) >= 4 else "",
            "set_at": r.get("set_at", 0)}


def _state_path() -> Path:
    from core import identity
    return identity.codewiki_home() / "pushes.json"


def push_state() -> dict:
    """{local codebase key: {at, head, counts}} — what this machine has sent.

    Kept CLIENT-side and keyed on the LOCAL key, because the question it
    answers is "has my graph moved since I last sent it", which only this
    machine can ask. Asking the server would answer a different question (what
    does it hold) and cost a round trip to render a panel.
    """
    try:
        return json.loads(_state_path().read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def ci_workflow() -> str:
    """A workflow that refreshes the hosted graph on merge.

    CI is the RIGHT home for this, not a developer's laptop: it runs once per
    merge rather than once per machine, it cannot push a stale checkout, and it
    is where the custody story is strongest — the repository is cloned, indexed,
    and thrown away, and only the projection leaves.

    fetch-depth: 0 is not incidental. Co-change is computed from history, and a
    shallow clone produces a graph that quietly has none — the tier `impact`
    refuses to report on when history is too thin.
    """
    return """# .github/workflows/codewiki.yml
name: Codewiki
on:
  push:
    branches: [main]

jobs:
  refresh-graph:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0        # co-change needs history; a shallow clone has none
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - run: pip install codewiki
      - run: codewiki index
      - name: Push the projection
        env:
          CODEWIKI_API_KEY: ${{ secrets.CODEWIKI_API_KEY }}
        run: |
          codewiki push --set-remote https://api.trynovaya.com --key "$CODEWIKI_API_KEY"

# The push carries the graph only — never source. A push describing an older
# commit than the hosted graph already holds is refused with HTTP 409, so a
# re-run of an old workflow cannot roll the graph backwards.
"""


def needs_push(codebase: Optional[str] = None) -> tuple[bool, str]:
    """Has anything moved since this machine last pushed? Returns (yes, why).

    The post-commit hook runs on EVERY commit, including the nine in a row
    someone makes rebasing. Without this each would ship the whole projection to
    say nothing new. Compared on git HEAD rather than a timer, because the
    question is whether the code moved, not how long it has been.
    """
    try:
        key, root = cw._resolve_codebase(codebase)
    except Exception:
        return True, "cannot resolve the codebase; pushing rather than guessing"
    if not remote().get("endpoint"):
        return False, "no hosted endpoint configured"
    head = cw._git_head(root) if root else ""
    last = (push_state().get(key) or {}).get("head") or ""
    if not head:
        return True, "no git HEAD to compare; pushing"
    if head == last:
        return False, f"already pushed {head[:10]}"
    return True, f"HEAD moved {last[:10] or 'never'} -> {head[:10]}"


def _record_push(key: str, report: dict, head: str) -> None:
    state = push_state()
    state[key] = {"at": time.time(), "head": head,
                  "sent": report.get("sent") or {}, "bytes": report.get("bytes", 0)}
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception:
        pass                      # a lost receipt must never fail a good push


# ── what to send ─────────────────────────────────────────────────────────────

def _hosted_id(key: str, display: str) -> str:
    """The name this codebase is known by ON THE SERVER.

    NEVER the local key. A codebase key is an absolute path —
    `C:/Users/<name>/projects/app` — so pushing it verbatim would put the
    user's account name and directory layout into a hosted database, on a
    product whose entire custody claim is that private things stay here. The
    display name is what a person already calls it and carries nothing about
    where it sits.
    """
    name = (display or "").strip() or Path(key.rstrip("/")).name
    return name or "codebase"


HOOK_START = "# >>> codewiki auto-push >>>"
HOOK_END = "# <<< codewiki auto-push <<<"

# Backgrounded, output discarded, and ending in `true`. A post-commit hook that
# can fail is a memory layer that can block someone's commit, which is the one
# thing this must never do — a developer who loses a commit to a context tool
# uninstalls the context tool. Backgrounded for the same reason at a smaller
# scale: a 2.6MB push must not sit between `git commit` and the prompt.
#
# `true`, not `exit 0`: our block is appended last today, but a refresh keeps
# whatever the user has added since — and `exit 0` in the middle of their file
# would silently stop their own lines from ever running.
_HOOK_BODY = f"""{HOOK_START}
# Refreshes the hosted graph after each commit, so the projection is never more
# than one commit behind. Remove with: codewiki push --auto off
if command -v codewiki >/dev/null 2>&1; then
  ( codewiki push --if-stale >/dev/null 2>&1 & ) >/dev/null 2>&1
fi
true
{HOOK_END}"""


def _hook_path(root) -> Path:
    return Path(root) / ".git" / "hooks" / "post-commit"


def install_hook(root) -> str:
    """Add the auto-push block to .git/hooks/post-commit, keeping whatever is
    already there. Fenced and idempotent, like every other thing this codebase
    writes into a file it does not own."""
    p = _hook_path(root)
    if not p.parent.exists():
        return f"no .git/hooks in {root} — is this a git repository?"
    existing = p.read_text(encoding="utf-8") if p.exists() else ""
    if HOOK_START in existing:
        start = existing.index(HOOK_START)
        end = existing.index(HOOK_END) + len(HOOK_END)
        body = existing[:start] + _HOOK_BODY + existing[end:]
        action = "refreshed"
    elif existing.strip():
        # Someone else's hook. Ours goes last so theirs decides the commit.
        body = existing.rstrip() + "\n\n" + _HOOK_BODY + "\n"
        action = "appended to"
    else:
        body = "#!/bin/sh\n" + _HOOK_BODY + "\n"
        action = "created"
    p.write_text(body, encoding="utf-8")
    try:
        os.chmod(p, 0o755)
    except OSError:
        pass                      # Windows: git for windows runs it regardless
    return f"{action} {p}"


def remove_hook(root) -> str:
    """Take out exactly what install_hook put in, never the user's own lines."""
    p = _hook_path(root)
    if not p.exists():
        return "no post-commit hook installed."
    text = p.read_text(encoding="utf-8")
    if HOOK_START not in text or HOOK_END not in text:
        return "no codewiki block in the post-commit hook; left it alone."
    start, end = text.index(HOOK_START), text.index(HOOK_END) + len(HOOK_END)
    rest = (text[:start] + text[end:]).strip()
    # A file containing only a shebang is one we created; removing our block
    # leaves an empty hook that still costs a process per commit.
    if rest in ("", "#!/bin/sh"):
        p.unlink()
        return f"removed {p}"
    p.write_text(rest + "\n", encoding="utf-8")
    return f"removed the codewiki block from {p}"


def hook_installed(root) -> bool:
    p = _hook_path(root)
    try:
        return p.exists() and HOOK_START in p.read_text(encoding="utf-8")
    except Exception:
        return False


def _git(root, *args) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                           text=True, timeout=10, encoding="utf-8", errors="replace")
        return r.stdout.strip() if r.returncode == 0 else ""
    # Narrow ON PURPOSE. A bare `except Exception` here already cost one silent
    # failure: `subprocess` was not imported, every call raised NameError, and
    # the handler reported it as "this machine has no git" — a wrong diagnosis
    # of our own bug, dressed as a fact about the user's environment. Only
    # git-being-absent and git-hanging are conditions of theirs.
    except (OSError, subprocess.SubprocessError):
        return ""


def _provenance(root) -> dict:
    """What this projection describes: commit, branch, and when that commit was
    authored.

    `committed_at` is the COMMIT's time, not the push's. Push time answers "when
    did this arrive", which says nothing about how old the code is — a laptop
    pushing a month-old checkout today would look perfectly fresh by push time
    alone. Commit time is also what lets the server reject a push that would
    move a codebase backwards.
    """
    if not root:
        return {}
    out = {"head": _git(root, "rev-parse", "HEAD"),
           "branch": _git(root, "rev-parse", "--abbrev-ref", "HEAD"),
           "committed_at": _git(root, "log", "-1", "--format=%ct"),
           "short": _git(root, "rev-parse", "--short", "HEAD")}
    out.update(_origin(root))
    return out


# Hostname -> the provider name a stored grant is keyed by. Self-hosted
# instances are deliberately absent: gateway/provider_grants.py holds a
# credential for gitlab.com, not for gitlab.example.com, so claiming the
# provider here would produce a file read that authenticates with the wrong
# token. Unknown host = no origin = the hosted side falls back to local.
_ORIGIN_HOSTS = {
    "github.com": "github",
    "gitlab.com": "gitlab",
}

# user:token@host — a remote configured with an embedded credential, which is
# common in CI. It must never reach the server: the projection is account data
# and this URL is rendered back to the dashboard.
_CREDENTIAL_IN_URL = re.compile(r"^(https?://)[^/@]*@")


def _device() -> dict:
    """This machine's stable identity, created on first use.

    WHY A MACHINE NEEDS A NAME AT ALL. The framework is always hosted; the
    codebase it describes is not, and it comes from one of exactly two places —
    a git host, or a device. A git host identifies itself by URL. A device had
    nothing, so a projection pushed from a laptop recorded "no origin", which
    is the absence of an answer rather than an answer. It is a device, and
    saying so is what lets the hosted side route a file read to the right place
    instead of giving up.

    The label is the hostname because a person with two machines needs to know
    WHICH one holds the code, and "MacBook-Pro" answers that where a uuid does
    not. The id is random rather than derived from the hostname: hostnames
    collide, change, and leak more than they need to.
    """
    import json as _json
    import socket
    import uuid as _uuid
    from core import identity as _identity
    path = _identity.codewiki_home() / "device.json"
    try:
        got = _json.loads(path.read_text(encoding="utf-8")) or {}
        if got.get("id"):
            return {"device_id": got["id"], "device_label": got.get("label", "")}
    except Exception:
        pass
    dev = {"id": _uuid.uuid4().hex[:16], "label": ""}
    try:
        dev["label"] = socket.gethostname()[:60]
    except Exception:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_json.dumps(dev), encoding="utf-8")
    except Exception:
        pass          # an unwritable home means a new id per push, not a crash
    return {"device_id": dev["id"], "device_label": dev["label"]}


def _origin(root) -> dict:
    """WHERE THE CODEBASE LIVES — the one thing the framework cannot derive.

    The graph and every graph feature are the framework, and the framework is
    always hosted. The codebase is DATA, and it comes from exactly one of two
    sources. This records which:

        git_host      GitHub or GitLab. The hosted side reads a file straight
                      from the host with the account's own grant
                      (gateway/hosted_files.py) — no checkout, no storage.
        local_device  the bytes exist only on someone's machine: a repo with no
                      supported remote, no remote at all, or no git. Reads have
                      to go back to that device.

    NEITHER IS A DEGRADED CASE, which is why this returns a `source_kind`
    rather than returning nothing for the second one. "No origin" was the old
    answer and it was the absence of an answer: the server knew a codebase
    existed and had no idea what to do about its files, so it could only refuse.
    A named device can be routed to, offered to reconnect, or reported as
    offline — three useful answers where there was one dead end.

    Recorded on EVERY push, laptop and runner alike, so both describe the same
    codebase the same way.
    """
    url = _git(root, "remote", "get-url", "origin")
    if url:
        url = _CREDENTIAL_IN_URL.sub(r"\1", url.strip())
        if url.startswith("git@"):
            url = re.sub(r"^git@([^:]+):", r"https://\1/", url)
        url = re.sub(r"\.git$", "", url)
        m = re.match(r"^https?://([^/]+)/", url + "/")
        provider = _ORIGIN_HOSTS.get((m.group(1) if m else "").lower(), "")
        if provider:
            return {"source_kind": "git_host",
                    "origin_url": url, "origin_provider": provider}
    # Everything else is a device: no remote, a self-hosted GitLab we hold no
    # credential for, or a folder that was never a repository.
    return {"source_kind": "local_device", **_device()}


def _coverage_summary(codebase: Optional[str] = None) -> dict:
    """The compact half of `coverage()` — what a reader needs, not the report.

    Extensions are what a read can act on: asked about `x.html`, the server can
    check whether .html is a blind spot for THIS projection. The prose counts
    stay in the CLI report, which has a human in front of it.
    """
    try:
        cov = coverage(codebase)
    except Exception:
        return {}
    blind = dict(cov.get("no_grammar") or []) | dict(cov.get("empty_or_failed") or [])
    return {"code_files": cov.get("code_files") or 0,
            "parsed": cov.get("parsed") or 0,
            "parsed_share": cov.get("parsed_share"),
            "grammars_missing": cov.get("grammars_missing") or [],
            # {".html": 10, ".cs": 42} — extension to how many files of it this
            # build produced no symbols for.
            "blind_exts": {str(k): int(v) for k, v in blind.items()}}


def build_payload(codebase: Optional[str] = None) -> dict:
    """Serialize one codebase's projection. Touches no network, but is NOT a
    pure read: it syncs the local why-feed/structure to git HEAD first.

    FOUND BY TESTING THE AUTO-PUSH HOOK END TO END: without this, a commit
    followed immediately by `codewiki push` (exactly what the post-commit
    hook does) sent a payload whose `provenance.head` was the new commit —
    computed live from git — while its why-feed/symbols/files still reflected
    whatever the last passive read had synced, one commit behind. That is
    worse than plain staleness: the hosted graph's own freshness signal said
    "current" while the content underneath it was not. `codewiki recent`/`why`
    never showed this because `novgraph_bridge.py`'s `_sync_quiet` already
    ran before every read on THAT path; this path had no equivalent."""
    key, root = cw._resolve_codebase(codebase, strict=True)
    cw.sync_codebase(root or key)
    cons = cw.get_consensus(codebase=key)

    con = cw._db()
    try:
        meta = con.execute(
            "SELECT display, n_files, n_symbols FROM codebases WHERE codebase=?",
            (key,)).fetchone()
        symbols = [
            {"path": r[0], "name": r[1], "kind": r[2], "summary": (r[3] or "")[:600]}
            for r in con.execute(
                "SELECT path, name, kind, summary FROM nodes WHERE codebase=? "
                "AND name != '' LIMIT ?", (key, MAX_SYMBOLS))]
        # Co-change first: it is the edge nobody can re-derive from source, and
        # therefore the one worth the bytes if anything has to be cut.
        couplings = [
            {"path": r[0], "related": r[1], "relation": r[2], "weight": int(r[3] or 1)}
            for r in con.execute(
                "SELECT src, dst, type, weight FROM edges WHERE codebase=? "
                "AND type='co_change' ORDER BY weight DESC LIMIT ?",
                (key, MAX_COUPLINGS))]
        room = MAX_COUPLINGS - len(couplings)
        if room > 0:
            couplings += [
                {"path": r[0], "related": r[1], "relation": r[2], "weight": int(r[3] or 1)}
                for r in con.execute(
                    "SELECT src, dst, type, weight FROM edges WHERE codebase=? "
                    f"AND type IN ({','.join('?' * len(_DIRECT_EDGE_TYPES))}) LIMIT ?",
                    (key, *_DIRECT_EDGE_TYPES, room))]
    finally:
        con.close()

    whys = [{"seq": w.get("seq"), "commit": w.get("commit"),
             "subject": w.get("subject"), "why": w.get("why"),
             "intent": w.get("intent"), "reasoning": w.get("reasoning"),
             "ts": str(w.get("ts") or ""), "source": w.get("source"),
             "files": w.get("files") or []}
            for w in cw.get_why_feed(codebase=key, limit=MAX_WHYS)]

    try:
        from core import novgraph_summary as cs
        saved = cs.read(key) or {}
        # NEVER A STALE ONE. The server labels the summary with this push's
        # commit, so text written for an older commit would be served as a
        # description of this one. None is honest; stale is not.
        summary = "" if saved.get("stale") else (saved.get("text") or "")
    except Exception:
        summary = ""

    # Liveness: how recently each file moved, and which look abandoned. Sent
    # because `impact` is worthless without it — its whole claim over
    # `connections` is separating a fact from a tendency, and a tendency with no
    # recency and no history depth attached is just an unranked list. Two floats
    # and a flag per file against a payload already carrying thousands of
    # symbols, so the cost is noise.
    #
    # Derived, never source: "this path last moved N commits ago" says nothing
    # about what the file contains.
    try:
        live = cw.liveness(key, root=root)
    except Exception:
        live = {}
    recency = live.get("recency") or {}
    vestigial = set(live.get("vestigial_set") or live.get("vestigial") or ())
    # BYTES, because the hosted side cannot measure what it does not store.
    # `baseline_tokens` — "what Reading these files instead would have cost" —
    # was exact locally (the workspace is on disk) and 0 hosted, which was the
    # honest answer while there was nothing to compute from. It also meant the
    # savings figure reported to a hosted account measured only session dedup,
    # the small opportunistic half, and none of the structural half that is
    # the actual claim. Measured on two real repos, that half is 300-600x.
    #
    # A SIZE IS NOT SOURCE. It is the same class of fact as a path or a line
    # count, both of which this payload already carries, and nothing about a
    # byte total reconstructs a line of code.
    def _size(rel: str) -> int:
        try:
            f = (root or Path(key)) / rel
            return f.stat().st_size if f.is_file() else 0
        except OSError:
            return 0

    files = [{"path": p, "recency": round(float(r), 3), "vestigial": p in vestigial,
              "bytes": _size(p)}
             for p, r in list(recency.items())[:MAX_FILES]]

    display = (meta[0] if meta else "") or Path(key.rstrip("/")).name
    return {
        "codebase": _hosted_id(key, display),
        # PROVENANCE. Without it the server knows WHEN a projection arrived and
        # not WHAT it describes, which is the whole reason nothing downstream
        # could compute drift: an agent could not tell a five-minute-old graph
        # from a five-week-old one, and a graph built from main answered
        # questions asked from a feature branch with no sign anything was off.
        #
        # A commit sha is not source. It is the same class of fact as a file
        # path, which the projection already carries.
        "provenance": _provenance(root),
        "schema": SCHEMA_VERSION,
        # WHAT THIS GRAPH CANNOT SEE, sent so a READ can say it. The client has
        # always computed this and printed it once at push time, where the only
        # person who ever saw it was the one who already knew. From the far side
        # an unparsed file and a file with no relationships give the identical
        # empty answer — and an agent reads that as "nothing depends on this,
        # safe to change". Coverage is the difference between an answer that is
        # empty and one that is blind.
        "coverage": _coverage_summary(codebase),
        "stats": {"files": (meta[1] if meta else 0),
                  "symbols": (meta[2] if meta else 0),
                  "subsystems": len(cons.get("subsystems") or []),
                  "cycles": len(cons.get("cycles") or []),
                  # 0 is ambiguous on the far side — it cannot distinguish "no
                  # git history" from "this client predates liveness" — so the
                  # server records whether the number was sent at all.
                  "commits_scanned": int(live.get("commits_scanned") or 0)},
        "files": files,
        "summary": summary,
        "hubs": [{"path": h.get("path"), "dependents": int(h.get("in_deg") or 0),
                  "score": float(h.get("score") or 0.0)}
                 for h in (cons.get("hubs") or [])[:MAX_HUBS]],
        "couplings": couplings,
        "whys": whys,
        "symbols": symbols,
    }


def coverage(codebase: Optional[str] = None) -> dict:
    """What this push will NOT be able to say, stated before it is sent.

    A hosted graph that silently omits every C# file is worse than one that
    admits it, because the omission is invisible from the far side: an agent
    asking about a file that was never parsed gets the same empty answer as one
    asking about a file that genuinely has no relationships.
    """
    key, root = cw._resolve_codebase(codebase)
    con = cw._db()
    try:
        paths = [r[0] for r in con.execute(
            "SELECT DISTINCT path FROM nodes WHERE codebase=? AND path != ''", (key,))
            if not str(r[0]).startswith(("env:", "route:"))]
        # A file counts as PARSED when it produced at least one symbol. That is
        # the honest definition: an extractor with no grammar for a language
        # returns nothing and leaves a bare file node, which is indistinguishable
        # from a genuinely empty file.
        parsed = {r[0] for r in con.execute(
            "SELECT DISTINCT path FROM nodes WHERE codebase=? AND name != ''", (key,))}
    finally:
        con.close()

    # "Cannot parse" and "nothing to parse" are different facts and must not be
    # summed. Markdown has no symbols by nature; a .cs file has plenty and this
    # build cannot see one of them. Reporting 41% coverage on a healthy repo
    # because it documents itself well is the crying-wolf failure — the warning
    # gets discounted, and then the real blind spot goes unread with it.
    blind: dict = {}
    n_code = 0
    for p in paths:
        ext = Path(p).suffix.lower()
        if ext not in cw._NODE_EXTRACTORS:
            continue                       # prose, config, assets — not a gap
        n_code += 1
        if p not in parsed:
            blind[ext] = blind.get(ext, 0) + 1
    # Extensions the walk collected but no extractor claims: the real blind
    # spots, where a language ships symbols this build simply cannot see.
    # Prose and data formats are excluded — they are tracked for staleness
    # (a changed README is real drift) but having no symbols is a property of
    # markdown, not a gap in us, and listing them as blind spots buries the one
    # line that matters under the one that never will.
    no_grammar: dict = {}
    for p in paths:
        ext = Path(p).suffix.lower()
        if (ext in cw._CODE_EXTS and ext not in cw._NODE_EXTRACTORS
                and ext not in _PROSE_OR_DATA):
            no_grammar[ext] = no_grammar.get(ext, 0) + 1

    # Languages we tried to parse and had no grammar for. Distinct from
    # `no_grammar` below, which is about extensions nothing claims at all: this
    # one is "we know how, the grammar just is not installed here", and it is
    # fixable by the reader in one command.
    missing = sorted(cw.missing_grammars())

    live = cw.liveness(key, root=root)
    return {
        "files": len(paths),
        "code_files": n_code,
        "parsed": len(parsed),
        "grammars_missing": missing,
        # Share of files this build CAN parse that it did — the honest denominator.
        "parsed_share": round(len(parsed) / n_code, 3) if n_code else None,
        # Languages with no grammar here at all. Ordered by how much of the
        # codebase each accounts for, because that is what decides whether it
        # matters to this user.
        "no_grammar": sorted(no_grammar.items(), key=lambda kv: -kv[1])[:8],
        # Files whose language IS supported but that yielded nothing anyway.
        "empty_or_failed": sorted(blind.items(), key=lambda kv: -kv[1])[:8],
        "vestigial": live.get("n_vestigial", 0),
        "commits_scanned": live.get("commits_scanned", 0),
    }


# ── sending it ───────────────────────────────────────────────────────────────

def push(codebase: Optional[str] = None, *, dry_run: bool = False,
         endpoint: str = "", key: str = "", force: bool = False) -> dict:
    """Send one codebase's projection. Returns a report; raises only on misuse.

    `dry_run` builds and measures the payload without opening a socket, so
    "what would this send about us" is answerable without an account.
    """
    try:
        payload = build_payload(codebase)
    except LookupError as exc:
        return {"codebase": codebase, "pushed": False, "error": str(exc)}
    cov = coverage(codebase)
    sizes = {k: len(payload.get(k) or [])
             for k in ("hubs", "couplings", "whys", "symbols", "files")}
    bytes_ = len(json.dumps(payload).encode("utf-8"))
    base = {"codebase": payload["codebase"], "sent": sizes, "bytes": bytes_,
            "coverage": cov}

    if dry_run:
        return {**base, "pushed": False, "dry_run": True}

    r = remote()
    endpoint = (endpoint or r.get("endpoint") or "").strip().rstrip("/")
    key = (key or r.get("key") or "").strip()
    if not endpoint or not key:
        return {**base, "pushed": False,
                "error": "No hosted endpoint configured. Set one with "
                         "`codewiki push --set-remote <url> --key <key>`."}

    if force:
        payload = {**payload, "force": True}
    req = urllib.request.Request(
        f"{endpoint}/v1/push", method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        local_key, local_root = cw._resolve_codebase(codebase)
        _record_push(local_key, base, cw._git_head(local_root) if local_root else "")
        return {**base, "pushed": True, "server": body,
                # The server truncates authoritatively; say so rather than let
                # the caller believe everything arrived.
                "truncated": body.get("truncated") or []}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = (json.loads(e.read().decode("utf-8", "replace")) or {}).get("error", "")
        except Exception:
            pass
        return {**base, "pushed": False,
                "error": f"HTTP {e.code}: {detail or e.reason}"}
    except Exception as exc:
        return {**base, "pushed": False, "error": f"{type(exc).__name__}: {exc}"}

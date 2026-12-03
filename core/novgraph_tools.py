"""
Novayagraph tool registry — THE single declaration of Novayagraph's agent-facing
surface. Every other surface is generated from this file and nothing else:

    MCP `tools/list` schemas      mcp_tools()
    OpenAI function-calling JSON  openai_tools()
    CLI subcommands + --help      add_cli_subparsers() / call_from_cli_args()
    capability menu (tiering)     capabilities_text()
    permission decisions          ToolSpec.effect
    docs                          ToolSpec.summary

Before this module the tool surface was declared in four places (the MCP TOOLS
array, the MCP _DISPATCH dict, the CLI's argparse tree, and the bridge), so
adding one tool meant four edits that could silently disagree — and did: Cursor
was fully supported while the CLI help still said "claude-code | codex". One
declaration removes the whole class of drift.

Two budgets are tracked here because they are what makes a growing tool surface
safe rather than a tax on every agent session:

  SCHEMA budget    what the tool DEFINITIONS cost, permanently, in every
                   session's context. Bounded by `tier`: only "core" tools are
                   advertised by default; "extended" tools are reachable via
                   capabilities()/invoke() and cost nothing until asked for.
  RESPONSE budget  what one CALL returns. Bounded by `typical_tokens` /
                   `max_tokens`, enforced by `call()` itself (`_enforce_budget`,
                   below) — not the optional gateway, so the ceiling holds on
                   every transport whether or not one is present — by
                   truncating at a line boundary and emitting a note rather
                   than overflowing.

DESIGN LOGIC in the summaries: they are written as TRIGGER CONDITIONS ("call
before modifying any non-trivial file"), not capability descriptions ("returns
reasoning history"). These strings are the decision text the calling model reads
when choosing whether to invoke Novayagraph at all — they are the single
highest-leverage text in the product, and they are free to change.

GROWTH CONTRACT — the surface is additive-only:
  * a shipped param's meaning is frozen; widen with a new optional param,
    narrow with a new tool
  * `since` records when a tool appeared; `deprecated` hides it from
    advertisement while keeping it callable
  * new tools default to tier="extended", so growth never raises the floor
"""
from __future__ import annotations

import argparse
import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from core import novgraph_bridge as bridge

MCP_PREFIX = "novgraph_"
# The 0.1.5 prefix. Accepted, never advertised: an agent that listed tools
# before a deploy keeps calling the old names for the rest of its session.
LEGACY_MCP_PREFIX = "codewiki_"

# Canonical name -> spec. Insertion-ordered: this is also the order tools are
# advertised in, so the most load-bearing ones come first.
REGISTRY: "dict[str, ToolSpec]" = {}


# ── declaration types ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class Param:
    """One parameter, in the ONE form every surface is projected from.

    `positional`/`nargs`/`short` exist only to reproduce the CLI's ergonomics
    (`novgraph why <target> -n 5`); MCP and HTTP ignore them and see a flat
    object schema. Keeping them here rather than in the CLI is what lets the
    parser be generated instead of hand-maintained."""
    name: str
    type: type = str
    required: bool = False
    default: Any = None
    help: str = ""
    positional: bool = False
    nargs: str | None = None      # "+" → CLI collects a list, joined on dispatch
    short: str = ""               # e.g. "-n"

    @property
    def json_type(self) -> str:
        return {str: "string", int: "integer", bool: "boolean"}.get(self.type, "string")


@dataclass(frozen=True)
class ToolSpec:
    name: str                     # canonical, unprefixed: "why"
    summary: str                  # trigger-condition phrasing (see module docstring)
    fn: Callable[..., str]
    params: tuple[Param, ...] = ()
    tier: str = "extended"        # core | extended
    cost: str = "free"            # free | model | slow
    effect: str = "read"          # read | write   → permission gateway
    since: str = "2.0"
    deprecated: bool = False
    typical_tokens: int = 300
    max_tokens: int = 1200
    cli_name: str | None = None   # when the CLI spells it differently ("record-why")

    @property
    def mcp_name(self) -> str:
        return MCP_PREFIX + self.name

    @property
    def cli_command(self) -> str:
        return self.cli_name or self.name

    @property
    def advertised(self) -> bool:
        """Whether this tool appears in the DEFAULT tool list. Deprecated tools
        stay callable forever but stop costing context."""
        return self.tier == "core" and not self.deprecated


def tool(**kw) -> Callable[[Callable[..., str]], Callable[..., str]]:
    """Register a function as a Novayagraph tool. The function keeps working as a
    plain Python call — the registry adds surfaces, it does not wrap behaviour."""
    def deco(fn: Callable[..., str]) -> Callable[..., str]:
        spec = ToolSpec(fn=fn, **kw)
        if spec.name in REGISTRY:
            raise ValueError(f"duplicate codewiki tool: {spec.name}")
        REGISTRY[spec.name] = spec
        return fn
    return deco


# ── the surface ─────────────────────────────────────────────────────────────
# Every implementation is a one-line pass-through to novgraph_bridge. That is
# deliberate and load-bearing: the registry DECLARES, the bridge IMPLEMENTS, and
# nothing here may query the graph directly (see tests/test_novgraph_tools.py,
# which asserts this file contains no SQL).

_CB = Param("codebase", str, help="indexed codebase name (default: the repo you are in)")


@tool(name="summary", tier="core", cost="slow", typical_tokens=700, max_tokens=2000,
      params=(_CB, Param("refresh", bool, default=False,
                         help="rewrite it from the current code")),
      summary="Read FIRST on an unfamiliar codebase: what the project IS, in prose — "
              "its purpose, how it fits together, which files are load-bearing, what "
              "recent work has been about. Whole-project orientation in one call. "
              "Says so when it predates the current code. This is the narrative; "
              "`overview` is the computed structure.")
def summary(codebase: str = "", refresh: bool = False, launch_dir=None) -> str:
    return bridge.summary(codebase, launch_dir=launch_dir, refresh=bool(refresh))


@tool(name="overview", tier="core", typical_tokens=450, max_tokens=1200, params=(_CB,),
      summary="Call once to orient before a non-trivial task: the de-facto "
              "architecture COMPUTED from the real dependency graph — load-bearing "
              "hubs (change these carefully), subsystems, layering, circular "
              "dependencies. This is the structure; `summary` is the prose narrative.")
def overview(codebase: str = "", launch_dir=None) -> str:
    return bridge.overview(codebase, launch_dir=launch_dir)


@tool(name="search", tier="core", typical_tokens=400, max_tokens=1500,
      params=(Param("query", str, required=True, positional=True, nargs="+",
                    help="keywords, symbol or file name"),
              Param("limit", int, default=12, short="-n", help="max results"),
              _CB),
      summary="Use INSTEAD of grep for 'where does X live', 'what does it do', or "
              "'is X still true' — returns signatures, locations and the design logic "
              "behind them, so the reasoning arrives with the location instead of a "
              "list of text matches. An identifier — function, class or CONSTANT — "
              "is matched exactly by name. Grep stays the tool for text that is not "
              "a name, and for code not yet committed.")
def search(query: str = "", limit: int = 12, codebase: str = "", launch_dir=None) -> str:
    return bridge.search(query, limit=limit, codebase=codebase, launch_dir=launch_dir)


@tool(name="why", tier="core", typical_tokens=350, max_tokens=1200,
      params=(Param("target", str, required=True, positional=True,
                    help="file path, symbol, or topic"),
              Param("limit", int, default=8, short="-n", help="max entries"),
              Param("precision", str, default="medium", short="-p",
                    help="precise (only substantively-reasoned changes) | "
                         "medium (default) | general (wider net, more entries)"),
              _CB),
      summary="Call BEFORE modifying any non-trivial file: the intent and tradeoffs "
              "recorded per commit — the constraint history git does not store and "
              "the code itself cannot show you. On a heavily-touched hub the log runs "
              "long and mostly drive-by: precision='precise' for entries with real "
              "recorded reasoning, 'general' for the wider net. `ask` gives the "
              "one-line version of this; come here for the full history.")
def why(target: str = "", limit: int = 8, precision: str = "medium",
       codebase: str = "", launch_dir=None) -> str:
    return bridge.why(target, limit=limit, precision=precision,
                      codebase=codebase, launch_dir=launch_dir)


@tool(name="connections", tier="core", typical_tokens=350, max_tokens=1200,
      params=(Param("target", str, required=True, positional=True,
                    help="file path or symbol name"), _CB),
      summary="Call before changing a file to see everything attached to it: imports, "
              "callers, inheritance, and git co-change coupling — files that "
              "historically move together with NO static link, which reading the code "
              "cannot reveal. Treat co-change as real coupling: if two files always "
              "move together, your change probably needs both. This is the MAP around "
              "a file; `impact` ranks the same ground by what breaks first.")
def connections(target: str = "", codebase: str = "", launch_dir=None) -> str:
    return bridge.connections(target, codebase=codebase, launch_dir=launch_dir)


@tool(name="impact", tier="core", typical_tokens=300, max_tokens=1200,
      params=(Param("target", str, required=True, positional=True,
                    help="file path or symbol you are about to change"), _CB),
      summary="Call IMMEDIATELY BEFORE writing an edit: the same ground as "
              "`connections`, ordered by CERTAINTY. Facts first — what imports or "
              "calls the target, which will break. Then history — what has moved with "
              "it before, including files with no import linking them. Says outright "
              "when the repo's history is too shallow for the second half to mean "
              "anything, rather than implying confidence it does not have.")
def impact(target: str = "", codebase: str = "", launch_dir=None) -> str:
    return bridge.impact(target, codebase=codebase, launch_dir=launch_dir)


@tool(name="recent", tier="core", typical_tokens=400, max_tokens=1500,
      params=(Param("limit", int, default=10, short="-n", help="max commits"), _CB),
      summary="First stop when debugging a regression or resuming work: recent indexed "
              "commits with the intent recorded for each. Inspect the working tree "
              "separately for uncommitted changes. Most regressions are in this list — "
              "read it before reading git history.")
def recent(limit: int = 10, codebase: str = "", launch_dir=None) -> str:
    return bridge.recent(limit=limit, codebase=codebase, launch_dir=launch_dir)


@tool(name="working", tier="core", typical_tokens=150, max_tokens=800, params=(_CB,),
      summary="What is being built right now — the uncommitted working-tree delta. "
              "Call when resuming a session or before committing. Local only: a "
              "hosted graph has no working tree to read.")
def working(codebase: str = "", launch_dir=None) -> str:
    return bridge.working(codebase, launch_dir=launch_dir)


@tool(name="index", tier="core", effect="write", cost="slow",
      typical_tokens=60, max_tokens=200,
      params=(Param("root", str, help="repo root (default: the launch repo)"),),
      summary="Run ONCE when a repo is not yet indexed — every other tool will say "
              "so. Indexes the repo and backfills its why-feed from git history. "
              "Read-only with respect to your code.")
def index(root: str = "", launch_dir=None) -> str:
    return bridge.index(root=root, launch_dir=launch_dir)


@tool(name="record_why", cli_name="record-why", tier="core", effect="write",
      typical_tokens=60, max_tokens=200,
      params=(Param("why", str, required=True, positional=True,
                    help="what this change was for"),
              Param("intent", str, help="the task/goal that drove it"),
              Param("reasoning", str, help="key decisions/tradeoffs made"),
              Param("commit", str, default="HEAD", help="commit ref")),
      summary="Call after every meaningful commit: attach YOUR intent and tradeoffs to "
              "it, so they become part of this codebase's memory. This is the "
              "write-back that makes the memory compound — what you record here is "
              "what the next session finds in `why`. Record the constraint you "
              "DISCOVERED, never a restatement of the diff.")
def record_why(why: str = "", intent: str = "", reasoning: str = "",
               commit: str = "HEAD", launch_dir=None) -> str:
    return bridge.record_why_for_commit(why, intent=intent, reasoning=reasoning,
                                        commit=commit, launch_dir=launch_dir)


@tool(name="update", typical_tokens=600, max_tokens=2500,
      params=(Param("ref", str, required=True, positional=True,
                    help="update number (#42), commit sha, or subject text"), _CB),
      summary="EVERYTHING about one change: recorded intent, the actual diff, files "
              "touched, blast radius, and other updates that touched the same files. "
              "Use when a one-line summary is not enough.")
def update(ref: str = "", codebase: str = "", launch_dir=None) -> str:
    return bridge.update(ref, codebase=codebase, launch_dir=launch_dir)


@tool(name="graph", typical_tokens=500, max_tokens=1800,
      params=(Param("focus", str, help="file/symbol to center on; empty = overview"),
              Param("depth", int, default=1, help="neighbourhood hops"), _CB),
      summary="Raw knowledge-graph edges around a node, including LLM-inferred "
              "runtime relations invisible to static analysis. `connections` covers "
              "most needs; reach here when you want the edge types themselves.")
def graph(focus: str = "", depth: int = 1, codebase: str = "", launch_dir=None) -> str:
    return bridge.graph(focus=focus, depth=depth, codebase=codebase, launch_dir=launch_dir)


@tool(name="ontology", typical_tokens=350, max_tokens=1200, params=(_CB,),
      summary="The DISCOVERED relationship schema — node kinds, relation "
              "types (static/git/inferred), and how much of the codebase the "
              "LLM inference pass has actually covered. Call when deciding "
              "how much to trust `connections`/`graph`'s inferred edges, or "
              "before triggering a full inference sweep from the dashboard.")
def ontology(codebase: str = "", launch_dir=None) -> str:
    return bridge.ontology(codebase, launch_dir=launch_dir)


@tool(name="codebases", typical_tokens=120, max_tokens=600,
      summary="List every codebase available here: the name each answers to and the remote or device it was indexed from. Two similar names can describe the same repository; the origin is what tells them apart. "
              "Call when working across repos, or when a query reports the current "
              "repo is not indexed — the name it wants is in this list.")
def codebases(launch_dir=None) -> str:
    return bridge.codebases(launch_dir=launch_dir)


# ── generated surfaces ──────────────────────────────────────────────────────

def specs(include_extended: bool = False) -> list[ToolSpec]:
    """The tools to ADVERTISE. Default is core-tier only: that keeps the schema
    budget flat (~800 tokens) no matter how large the registry grows."""
    return [s for s in REGISTRY.values()
            if (include_extended and not s.deprecated) or s.advertised]


def mcp_tools(include_extended: bool = False) -> list[dict]:
    out = []
    for s in specs(include_extended):
        props, required = {}, []
        for p in s.params:
            d = {"type": p.json_type}
            if p.help:
                d["description"] = p.help
            if p.default is not None and not p.required:
                d["description"] = (d.get("description", "") +
                                    f" (default: {p.default})").strip()
            props[p.name] = d
            if p.required:
                required.append(p.name)
        out.append({"name": s.mcp_name, "description": s.summary,
                    "inputSchema": {"type": "object", "properties": props,
                                    "required": required}})
    return out


def openai_tools(include_extended: bool = False) -> list[dict]:
    """The same surface as OpenAI function-calling JSON, so any custom agent loop
    can use Novayagraph by pasting an array — no MCP client required."""
    return [{"type": "function",
             "function": {"name": t["name"], "description": t["description"],
                          "parameters": t["inputSchema"]}}
            for t in mcp_tools(include_extended)]


def capabilities_text() -> str:
    """The on-demand menu of the EXTENDED tier — the 'level 1' of tool loading.
    Costs nothing until an agent asks for it, which is the whole point of tiering."""
    ext = [s for s in REGISTRY.values() if not s.advertised and not s.deprecated]
    if not ext:
        return "No additional tools beyond the ones already available."
    lines = [f"{len(ext)} additional Novayagraph tools, callable via "
             f"{MCP_PREFIX}invoke(op=..., ...):", ""]
    for s in ext:
        args = ", ".join(p.name for p in s.params if p.name != "codebase")
        lines.append(f"  {s.name}({args}) — {s.summary.split('.')[0]}.")
    return "\n".join(lines)


def get(name: str) -> ToolSpec | None:
    """Resolve a tool by canonical name or MCP name ('why' or 'novgraph_why')."""
    n = (name or "").strip()
    for prefix in (MCP_PREFIX, LEGACY_MCP_PREFIX):
        if n.startswith(prefix):
            n = n[len(prefix):]
            break
    return REGISTRY.get(n)


def call(name: str, args: dict | None = None, launch_dir=None, dedup=None) -> str:
    """Dispatch by name. Raises LookupError for unknown tools — the same class the
    bridge raises for an unindexed repo, so callers need one except clause.

    `dedup` is an optional `(tool_name, text) -> text` callback, injected the same
    way `embed`/`complete` are injected elsewhere in this codebase — this file
    still never imports the gateway, but a transport that HAS one can supply the
    behavior. Applied only to `effect="read"` tools: a write tool (index,
    record_why) is an action with side effects, not an idempotent query, and
    must never have its result suppressed as "already told you"."""
    spec = get(name)
    if spec is None:
        known = ", ".join(sorted(REGISTRY))
        raise LookupError(f"Unknown Novayagraph tool '{name}'. Available: {known}")
    kw = dict(args or {})
    # A CLI nargs="+" param arrives as a list; every other surface sends a string.
    for p in spec.params:
        if p.nargs == "+" and isinstance(kw.get(p.name), list):
            kw[p.name] = " ".join(kw[p.name])
    # DROP WHAT THIS TOOL NEVER DECLARED. The registry is the single declaration
    # of the agent-facing surface, so an argument it does not list is not part of
    # the contract — and splatting it raises TypeError from inside the bridge,
    # which reaches the caller as "search() got an unexpected keyword argument".
    #
    # The case that found this: the SDK attaches `head` and `branch` to every
    # call so a hosted graph can report exactly how far it has drifted. Only
    # five tools accept them, and only the HOSTED port does — so every SDK call
    # against a local endpoint failed, and four of nine failed against the
    # hosted one. Enrichment a caller cannot know is unsupported has to degrade,
    # not abort the call it was meant to improve.
    declared = {p.name for p in spec.params}
    kw = {k: v for k, v in kw.items() if k in declared}
    text = _enforce_budget(spec.fn(**kw, launch_dir=launch_dir), spec.max_tokens)
    if dedup is not None and spec.effect == "read":
        text = dedup(spec.name, text)
    return text


# THE NAME THE USER SEES. Novaya is the company, Novayagraph the product, and this
# line is the single most-rendered piece of text either name appears in — it
# ships on every call, on every surface, in whatever transcript the host draws.
# The product name alone was doing all the identity work; a person watching an
# agent work had no reason to learn who makes it.
#
# ONE CONSTANT, because the prefix used to be hand-typed into twenty-odd string
# literals and a rebrand is exactly the change that leaves three of them behind.
# That is the same drift the module docstring above describes for the tool
# surface itself, and the fix is the same: declare it once, build the rest.
BRAND = "Novayagraph"

# THE LIVE LINE SAYS "thinking", not the product name twice. This is the label
# a host draws WHILE the call is in flight, next to a spinner, and it is
# answering the question a watcher actually has — what is it doing right now —
# rather than restating which vendor's tool is mounted. The host already prints
# the server name ("codewiki-hosted") on its own; repeating the product there
# spent the line's only slot on something the user could already see.
#
# The full BRAND still signs the ANSWER (gateway/hosted_port.py's trailing
# "— Novayagraph · ..." line), which is the right place for attribution:
# that one is read after the fact, by someone deciding what produced a claim.
# Live status and attribution are two jobs, and one string was doing both
# badly.
#
# "Novayagraph" because that is the command the user typed and the name agents are
# told to announce. One prefix for the live line AND the answer's opener -- two
# ("Novaya thinking", "Novayagraph thinking") read as two different tools.
STATUS_PREFIX = "Novayagraph thinking"


def _line(phrase: str) -> str:
    """One live status line. Every user-visible string in this section is built
    here, so the prefix can never be half-applied."""
    return f"{STATUS_PREFIX}: {phrase}"


# `ask` isn't a registry entry (it lives in gateway/; core/ may never import
# it), so its interstitial can't come from interstitial_for below — a shared
# constant instead, so the CLI's ask branch and the MCP server's progress
# notifications say the exact same thing rather than two hand-typed strings
# drifting apart.
ASK_INTERSTITIAL = _line("pulling that together from the graph...")

# WHAT THE USER SEES WHILE A CALL IS IN FLIGHT — "Novaya thinking: <what is
# happening>", composed per call.
#
# This is the ONLY expressive surface there is. A tool NAME is constrained from
# both sides: the model reads it to choose, and it ships in the schema on every
# single request, so "trace_blast_radius" costs tokens forever to read better
# once. An interstitial is prose, sent once per call, seen by a person — so the
# verbs belong here and the names stay short.
#
# Said as what Novayagraph is DOING, not which function was entered: "tracing the
# blast radius" is the thing that took the time, and it tells someone watching
# whether the agent asked a sensible question. "using novgraph_connections"
# tells them a symbol was resolved.
#
# THESE ARE THE LINES FOR A CALL THAT NAMED NOTHING (overview, recent,
# codebases, and any tool invoked with no subject). A call that DID name
# something is described by _DESCRIBE below instead, which is where most of
# them go. No trailing "..." — describe() adds it once, after the modifiers.
INTERSTITIALS = {
    "summary":     ("reading what this project is",
                    "taking in what this project is"),
    "overview":    ("mapping the architecture",
                    "laying out the architecture"),
    "search":      ("searching the graph",
                    "combing the graph"),
    "why":         ("recalling why this exists",
                    "digging up why this exists"),
    "connections": ("tracing the blast radius",
                    "mapping the blast radius"),
    "impact":      ("checking what this change reaches",
                    "working out what this change reaches"),
    "recent":      ("reading the latest recorded changes",
                    "catching up on the latest recorded changes"),
    "working":     ("reading uncommitted work",
                    "looking over uncommitted work"),
    "record_why":  ("recording the reasoning",
                    "writing the reasoning back"),
    "update":      ("opening that change",
                    "pulling up that change"),
    "graph":       ("walking the graph",
                    "stepping through the graph"),
    "ontology":    ("reading the discovered schema",
                    "reading back the discovered schema"),
    "codebases":   ("listing indexed codebases",
                    "checking which codebases are indexed"),
    # `index` and `summary`-on-refresh keep their own longer, reason-bearing
    # lines in interstitial_for: they are the genuinely slow calls, and a person
    # waiting on one deserves to know why rather than watch a verb.
}

# THE SAME LINE, WITH THE SUBJECT IN IT. A verb alone tells a watcher that
# Novayagraph ran; it does not tell them whether it was asked a sensible question.
# "…tracing the blast radius..." and "…tracing the blast radius of
# gateway/hosted_port.py..." cost the same to render, and only the second lets
# someone reading the transcript catch the agent resolving the WRONG target —
# which is the failure this surface is best placed to reveal, because the tool
# result that follows will look perfectly well-formed either way.
#
# Keyed by the param that carries the subject, because it is not always
# `target`: search takes `query`, update takes `ref`, graph takes `focus`. Any
# tool absent here has no subject worth naming (overview, recent, codebases)
# and keeps its plain line above.
_SUBJECT_PARAM = {"why": "target", "connections": "target", "impact": "target",
                  "search": "query", "update": "ref", "graph": "focus"}


# ── DESCRIBING THE TASK, RATHER THAN NAMING THE TOOL ────────────────────────
#
# A fixed sentence per tool was a tell. The line is rendered on every call an
# agent makes, so a person watching a session reads the same sentence a dozen
# times and correctly concludes a template is being stamped.
#
# Worse, one sentence per tool cannot be accurate. `why` on a FILE, on a SYMBOL
# and on a free-text TOPIC are three different questions, and "recalling why
# {s} exists" is only true of the first — a symbol is not something that
# "exists" in the sense a reader takes from that line, and a topic is not a
# thing at all.
#
# So the line is COMPOSED, out of what the call actually contains:
#
#     verb        chosen for the tool AND for what kind of thing was named
#     subject     the argument itself, verbatim and bounded
#     codebase    named only when the caller named one
#     modifier    the other arguments, and only when they were really set
#
# Two calls to the same tool now read differently because they ARE different,
# which is the only kind of variety worth having here. Nothing is decorative:
# every clause is derived from an argument that was really passed, so the line
# can be read as evidence of what was asked rather than as flavour text.
#
# THE VARIANTS STAY INSIDE THE TOOL'S OWN VOCABULARY. "tracing"/"mapping the
# blast radius" is a rephrasing; "having a look" is a different claim about
# what ran. This line is the only description of Novayagraph most users will ever
# read, so variety may never cost precision about what actually happened.
_DESCRIBE = {
    "why": {
        "file":   ("recalling why {s} exists",
                   "reading back the decisions behind {s}"),
        "dir":    ("recalling why everything under {s} exists",
                   "reading back the decisions behind {s}"),
        "symbol": ("recalling why {s} was written this way",
                   "reading back the decisions behind {s}"),
        "phrase": ("digging through what was recorded about {s}",
                   "reading back what was decided about {s}"),
    },
    "connections": {
        "file":   ("tracing the blast radius of {s}",
                   "tracing what changes together with {s}"),
        "dir":    ("tracing what everything under {s} is wired into",
                   "tracing the blast radius of {s}"),
        "symbol": ("tracing what calls and imports {s}",
                   "tracing the blast radius of {s}"),
        "phrase": ("tracing the blast radius of {s}",
                   "mapping what {s} is wired into"),
    },
    "impact": {
        "file":   ("working out what changing {s} would reach",
                   "checking what a change to {s} would touch"),
        "dir":    ("working out what changing {s} would reach",
                   "checking what a change under {s} would touch"),
        "symbol": ("checking what depends on {s}",
                   "working out what changing {s} would reach"),
        "phrase": ("checking what changing {s} reaches",
                   "working out what changing {s} would reach"),
    },
    "search": {
        "file":   ("looking {s} up in the graph",
                   "finding what the graph holds on {s}"),
        "dir":    ("searching the graph under {s}",
                   "finding what the graph holds under {s}"),
        "symbol": ("finding where {s} lives and what it does",
                   "looking {s} up in the graph"),
        "phrase": ("searching the graph for {s}",
                   "combing the graph for {s}"),
    },
    "update": {
        "file":   ("opening the change to {s}", "pulling up the change to {s}"),
        "dir":    ("opening the change to {s}", "pulling up the change to {s}"),
        "symbol": ("opening {s}", "pulling up {s}"),
        "phrase": ("opening {s}", "pulling up {s}"),
    },
    "graph": {
        "file":   ("walking the graph around {s}",
                   "stepping out through what {s} connects to"),
        "dir":    ("walking the graph under {s}",
                   "stepping out through what {s} connects to"),
        "symbol": ("walking the graph around {s}",
                   "stepping out through what {s} connects to"),
        "phrase": ("walking the graph around {s}",
                   "stepping out through what {s} connects to"),
    },
}

_SUBJECT_MAX = 60      # a status line, not a paragraph

# A path, a directory, or a name. Deliberately cheap and deliberately WRONG-
# TOLERANT: guessing "symbol" for a topic costs a slightly odd sentence and
# nothing else — this classification reaches the WORDING only, never the query.
_LOOKS_LIKE_PATH = re.compile(r"[/\\]")
_LOOKS_LIKE_NAME = re.compile(r"^[A-Za-z_][\w.]*$")
_DOC_EXTS = r"json|ya?ml|toml|md|txt|cfg|ini|lock"


def _shape(text: str) -> str:
    """'file' | 'dir' | 'symbol' | 'phrase' — what kind of thing was named."""
    if not text:
        return ""
    if text.endswith(("/", "\\")):
        return "dir"
    if re.search(r"\.(?:" + _CODE_EXTS + "|" + _DOC_EXTS + r")$", text, re.I):
        return "file"
    if _LOOKS_LIKE_PATH.search(text):
        return "phrase" if " " in text else "dir"
    if " " in text.strip():
        return "phrase"
    return "symbol" if _LOOKS_LIKE_NAME.match(text) else "phrase"


def _pick(options: tuple[str, ...], seed: str) -> str:
    """One of `options`, chosen deterministically from the call it describes.

    NOT random. random.choice would make the same call read differently on a
    retry, which turns a status line into noise: a watcher comparing two
    transcripts could not tell a reworded line from a different call. The seed
    is the call itself, so identical work always narrates identically and
    DIFFERENT work is what moves the wording. It is also what keeps this
    surface testable — every assertion in the suite compares against
    interstitial_for itself and stays exact.

    crc32 rather than hash(): PYTHONHASHSEED randomises str hashing per
    process, so hash() would re-roll every phrase on each server restart — the
    same instability as random.choice, arriving once a day instead of once a
    call."""
    if len(options) == 1:
        return options[0]
    return options[zlib.crc32(seed.encode("utf-8", "replace")) % len(options)]


def _modifier(name: str, args: dict) -> str:
    """The one argument worth mentioning beyond the subject, or "".

    ONE, not all of them. Every clause added here is read on every call, and a
    status line that grows to a sentence and a half stops being scannable —
    which is the whole job. Only arguments the caller actually SET appear: a
    default repeated back describes the tool, not the task.
    """
    try:
        if name == "why":
            p = str(args.get("precision") or "").strip().lower()
            if p == "precise":
                return "only the substantively-reasoned entries"
            if p == "general":
                return "casting a wide net"
        if name == "graph":
            d = args.get("depth")
            if isinstance(d, int) and not isinstance(d, bool) and d > 1:
                return f"{d} hops out"
        if name in ("recent", "search", "why"):
            n = args.get("limit")
            spec = get(name)
            default = next((p.default for p in spec.params if p.name == "limit"), None)
            if (isinstance(n, int) and not isinstance(n, bool)
                    and n != default and 0 < n <= 999):
                noun = "results" if name == "search" else "entries"
                return f"up to {n} {noun}"
    except Exception:
        return ""
    return ""


def _subject(spec: "ToolSpec", args: dict | None) -> str:
    """The displayable subject of this call, or "" when there is none.

    Tolerates the shapes every surface actually sends: a CLI nargs="+" query
    arrives as a list, an MCP client may send None, and a caller may pass an
    argument the tool never declared. None of that may raise — narrating a call
    must never become a new way for it to fail (the same rule _mcp_progress
    states on its own try/except)."""
    key = _SUBJECT_PARAM.get(spec.name)
    if not key or not args:
        return ""
    raw = args.get(key)
    if isinstance(raw, (list, tuple)):
        raw = " ".join(str(x) for x in raw)
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    return text if len(text) <= _SUBJECT_MAX else text[:_SUBJECT_MAX - 1] + "…"


def _codebase(args: dict | None) -> str:
    """The codebase, when the CALLER named one. Never the resolved default: a
    key holding one repo would otherwise repeat its own name on every line."""
    if not args:
        return ""
    return " ".join(str(args.get("codebase") or "").split())[:40]


def describe(name: str, args: dict | None = None) -> str | None:
    """The composed 'what is happening' clause for one call — no brand prefix,
    no trailing ellipsis. None for an unknown tool.

    Split out from interstitial_for so the composition is testable on its own,
    and so a later surface that wants the clause in a different frame (a
    dashboard row, a log line) does not have to strip a prefix back off it."""
    spec = get(name)
    if spec is None:
        return None
    args = args or {}
    subject = _subject(spec, args)
    cb = _codebase(args)
    shapes = _DESCRIBE.get(spec.name)
    seed = f"{spec.name}|{subject}|{cb}"
    if subject and shapes:
        phrase = _pick(shapes.get(_shape(subject)) or shapes["phrase"],
                       seed).format(s=subject)
    else:
        options = INTERSTITIALS.get(spec.name)
        if not options:
            return f"using {spec.name}"
        phrase = _pick(options, seed)
    if cb:
        # PARENTHESISED, not " in {cb}". Several phrasings already end in a
        # preposition ("looking X up in the graph"), and appending another
        # produced "in the graph in Novaya-site" — which reads as two places.
        # A bracket carries "this repository" without competing for the
        # sentence's grammar, whatever the phrase before it happens to be.
        phrase += f" ({cb})"
    mod = _modifier(spec.name, args)
    return f"{phrase}, {mod}" if mod else phrase


def interstitial_for(name: str, *, refresh: bool = False,
                     args: dict | None = None) -> str | None:
    """The branded 'Novayagraph: ...' status line for one tool call — the ONE
    place this wording is decided, so every surface that shows one (the CLI, the
    stdio MCP server's progress notifications, the hosted server's) cannot drift
    from the others. `name` accepts either form ('why' or 'novgraph_why'), same
    as `get()`. Returns None when there is nothing worth saying: an unrecognized
    tool, or the FAST branch of a tool (`summary` without --refresh) that is only
    SOMETIMES slow — printing "rewriting..." on a cached read would be a lie
    about what is actually happening.

    `args` is the call's own arguments, and passing them is what turns a label
    into a description: the line then names what is being looked at, what kind of
    thing it is, which codebase was asked for, and which of the call's other
    options were set. It stays optional, and a caller that omits it gets a
    correct generic line — this surface is rendered on the happy path of every
    call, so it degrades rather than raising or changing shape when a caller has
    nothing to give it.

    `index` and `summary` (refresh=True) get a longer, reason-bearing line since
    they are the genuinely slow calls.
    """
    spec = get(name)
    if spec is None:
        return None
    if spec.name == "index":
        return _line("indexing (walking the repo + backfilling why-history — "
                     "can take a while on a large one)...")
    if spec.name == "summary" and refresh:
        # The fast path is no longer silent. Saying nothing was right while the
        # only alternative was "rewriting...", which would have been a lie about
        # a cached read — but "reading what this project is" is true either way,
        # and a call that renders nothing looks to the person watching like the
        # agent stalled rather than like it answered instantly.
        return _line("rewriting the whole-project summary from current code...")
    clause = describe(spec.name, args)
    return _line(f"{clause}...") if clause else None


# Same convention as gateway/__init__.py's CHARS_PER_TOKEN — a rough-but-stable
# 4-chars-per-token estimate, so a caller's budget means the same thing whether
# the gateway ever sees the call or not.
CHARS_PER_TOKEN = 4


def _enforce_budget(text: str, max_tokens: int) -> str:
    """`max_tokens` was a documented ceiling with nothing behind it: this file's
    own module docstring says "the gateway enforces by truncating", but the
    gateway is optional (deleting it must leave this file fully working — see
    connection_gateway's one-way dependency), and its own truncation lives
    inside `ask()` specifically, never here. So standalone — CLI or MCP, gateway
    present or not — a call could return arbitrarily more than its declared
    budget. This is the one choke point every transport already passes through,
    so enforcing here fixes both at once. Cuts at the last full line under the
    limit (never mid-line) — a truncation the caller cannot see the shape of is
    worse than a short answer it can act on."""
    limit = max(200, max_tokens) * CHARS_PER_TOKEN
    if len(text) <= limit:
        return text
    lines, used, kept = text.split("\n"), 0, []
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1
    body = "\n".join(kept).rstrip()
    return body + "\n[truncated — call again with a narrower target for the rest]"


# ── token-savings measurement ────────────────────────────────────────────────
# The product claim ("Novayagraph reduces an agent's token spend, it does not add
# to it") is only real if something measures it against the alternative an
# agent would otherwise reach for: Grep the repo, then Read the files it finds.
# Every tool response already cites its findings as `path` or `path:line` (see
# the search/why/connections formatters in novgraph_bridge.py) — the same
# citations an agent would act on to go Read those files itself — so scanning
# a response for that shape is a faithful proxy for "what would this call have
# cost as a manual sweep instead", with no per-tool wiring required.
_CODE_EXTS = (r"py|js|jsx|mjs|cjs|ts|tsx|go|java|kt|kts|rb|rs|c|cc|cxx|cpp|h|hpp|"
              r"cs|php|swift|scala|m|mm|sql|sh|ps1|md|json|ya?ml|toml|html|css")
_FILE_PATH_RE = re.compile(
    r"\b([\w][\w./\\-]*\.(?:" + _CODE_EXTS + r"))(?=[:\s,)\]`]|$)")


def extract_cited_paths(text: str, limit: int = 25) -> list[str]:
    """Distinct file paths a response cites, in the order they first appear.
    Capped, because a `why` answer over a hub file can cite dozens of commits'
    worth of files and the baseline this feeds only needs a representative
    sample, not an exhaustive one."""
    seen: set[str] = set()
    out: list[str] = []
    for m in _FILE_PATH_RE.finditer(text or ""):
        p = m.group(1)
        if p not in seen:
            seen.add(p)
            out.append(p)
            if len(out) >= limit:
                break
    return out


def estimate_read_baseline_tokens(paths: list[str],
                                  launch_dir: "Path | str | None" = None) -> int:
    """What Reading these files in full — the manual alternative to this tool
    call — would have cost, in tokens.

    Local-only and exact rather than estimated: the workspace is on disk for
    every local caller, so this reads real file sizes off it, the same way
    novgraph_bridge's own line-count formatter does. A hosted call has no
    checkout to read (the graph persists, source never does — see 'graph
    only, never source at rest') and must report 0 rather than fabricate a
    number; HostedMemory.baseline_tokens does exactly that until file-size
    metadata is carried in the pushed projection itself."""
    if not paths:
        return 0
    root = Path(launch_dir) if launch_dir else Path.cwd()
    total = 0
    for p in paths:
        try:
            fp = root / p
            if fp.is_file():
                total += fp.stat().st_size
        except OSError:
            continue
    return total // CHARS_PER_TOKEN


# ── CLI projection ──────────────────────────────────────────────────────────

def add_cli_subparsers(sub: "argparse._SubParsersAction") -> None:
    """Generate the whole memory-command surface of the `codewiki` CLI. Commands
    that are NOT memory tools (connect/disconnect/agents/observe/gateway) are
    added by the CLI itself — they act on the connection, not on the graph."""
    for s in specs(include_extended=True):
        # First sentence only: --help is a menu, not documentation.
        p = sub.add_parser(s.cli_command, help=s.summary.split(". ")[0].rstrip("."))
        for prm in s.params:
            if prm.positional:
                kw: dict = {"help": prm.help}
                if prm.nargs:
                    kw["nargs"] = prm.nargs
                p.add_argument(prm.name, **kw)
            elif prm.type is bool:
                p.add_argument(f"--{prm.name}", action="store_true", help=prm.help)
            else:
                flags = [f"--{prm.name.replace('_', '-')}"]
                if prm.short:
                    flags.insert(0, prm.short)
                p.add_argument(*flags, dest=prm.name, type=prm.type,
                               default=prm.default if prm.default is not None
                               else ("" if prm.type is str else None),
                               help=prm.help)
        p.set_defaults(_tool=s.name)


def call_from_cli_args(a: argparse.Namespace, dedup=None) -> str:
    """Invoke the tool an argparse Namespace selected, passing only the params
    that tool actually declares (argparse carries extras like `cmd`)."""
    spec = get(getattr(a, "_tool", "") or "")
    if spec is None:
        raise LookupError(f"no Novayagraph tool bound to command '{getattr(a, 'cmd', '')}'")
    args = {p.name: getattr(a, p.name) for p in spec.params if hasattr(a, p.name)}
    return call(spec.name, args, dedup=dedup)

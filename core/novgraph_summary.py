"""
The whole codebase, in words — for a person and for an agent, the same text.

WHAT THIS MUST ACHIEVE (the contract the code below is held to):

  1. DEFINE THE PROJECT, FROM THE CODE. Open by saying what this software IS,
     composed from what the code itself shows: the shape of the surface it
     exposes, what its most depended-on parts say they do, and the vocabulary
     those descriptions share.

     Explicitly NOT from prose files. README and agent-instruction files drift
     from the code, describe intent rather than fact, and are often aspirational
     — quoting one produced a confident, outdated definition of the very repo
     this was built in. A rule that names README.md also fails the wider test:
     it does not generalise to a repo that documents elsewhere, in another
     language, or not at all. The code is what is true today; documents are a
     claim about it.

  2. EXPLAIN WHAT IT DOES, not what shape it is. Function comes from the
     docstrings its classes and functions carry, the surface it exposes, and the
     intent recorded behind its changes. File counts, dependency counts and
     "N subsystems" describe a skeleton and answer nothing a reader asked.

  3. STAY TRUE ON ITS OWN. It records the git HEAD and index generation it was
     written from, reports when the code has moved past that, and is rewritten
     on idle — so it converges on the truth without anyone remembering to ask.
     A summary that silently describes last month's code is worse than none,
     because neither a human nor an agent can tell.

  4. READ AS LANGUAGE. Whole sentences that a person would say. No bullet soup,
     no mangled identifiers, no internal plumbing (`_QueueItem` answers nothing),
     no restating the same fact twice.

  5. NEVER BE ABSENT. With a model assigned it is written prose; with none it is
     still every fact in plain sentences. The summary is a feature of the graph,
     not of having an API key.

Two layers make that possible: EVIDENCE (measured, in novgraph.summary_evidence)
and PROSE (written from it). Keeping them
apart is what lets the model write from measurements rather than from its own
impression of the code, and what lets the whole thing degrade gracefully.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

_MAX_PROSE_TOKENS = 900


# ── storage ──────────────────────────────────────────────────────────────────

def _table(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS summaries (
        codebase   TEXT PRIMARY KEY,
        text       TEXT,
        source     TEXT,      -- 'model' | 'derived'
        head       TEXT,      -- git HEAD the summary describes
        indexed_at REAL,      -- index generation it was written from
        files      INTEGER,
        made_at    REAL
    )""")


def load(codebase: str) -> Optional[dict]:
    from core import novgraph as cw
    con = cw._db()
    try:
        _table(con)
        r = con.execute("SELECT text, source, head, indexed_at, files, made_at "
                        "FROM summaries WHERE codebase=?", (codebase,)).fetchone()
    finally:
        con.close()
    if not r:
        return None
    return {"text": r[0], "source": r[1], "head": r[2], "indexed_at": r[3],
            "files": r[4], "made_at": r[5]}


def store(codebase: str, text: str, source: str, evidence: dict) -> None:
    from core import novgraph as cw
    con = cw._db()
    try:
        _table(con)
        con.execute(
            "INSERT INTO summaries (codebase, text, source, head, indexed_at, files, made_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(codebase) DO UPDATE SET "
            "text=excluded.text, source=excluded.source, head=excluded.head, "
            "indexed_at=excluded.indexed_at, files=excluded.files, made_at=excluded.made_at",
            (codebase, text, source,
             (evidence.get("staleness") or {}).get("current_head", ""),
             evidence.get("indexed_at") or 0, evidence.get("files") or 0, time.time()))
        con.commit()
    finally:
        con.close()


def is_stale(codebase: str, evidence: Optional[dict] = None) -> bool:
    """True when the codebase has moved since the summary was written. A summary
    that silently describes last month's code is worse than none: the reader
    cannot tell, and neither can an agent."""
    from core import novgraph as cw
    saved = load(codebase)
    if not saved:
        return True
    ev = evidence or cw.summary_evidence(codebase)
    st = ev.get("staleness") or {}
    if st.get("current_head") and saved.get("head") != st["current_head"]:
        return True
    if (ev.get("indexed_at") or 0) > (saved.get("indexed_at") or 0):
        return True
    return bool(st.get("stale"))


# ── GOAL 1: define what the project IS ───────────────────────────────────────
# Derived from the CODE, never from a list of blessed filenames. An earlier
# version read README/CLAUDE.md and returned that repo's stale positioning
# verbatim — prose drifts, and a summary that repeats an out-of-date sentence is
# worse than one that says nothing. It is also the wrong shape: a rule that
# names README.md does not generalise to a repo that keeps its docs elsewhere,
# in another language, or not at all.
#
# So the definition is composed from three things every codebase has, whatever
# it is written in:
#   • the SHAPE OF ITS SURFACE  — what the outside world can reach it through
#   • what its MOST DEPENDED-ON parts say they do (their own docstrings)
#   • the vocabulary those descriptions share — what the software is ABOUT
# No language, framework, filename or domain is named anywhere below.

_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "for", "in", "on", "with", "by",
    "from", "into", "that", "this", "it", "its", "is", "are", "be", "as", "at",
    "not", "no", "one", "any", "all", "each", "per", "when", "then", "than",
    "so", "if", "but", "can", "will", "may", "must", "should", "would", "has",
    "have", "had", "was", "were", "been", "do", "does", "done", "used", "using",
    "use", "via", "over", "under", "after", "before", "only", "also", "same",
    "other", "new", "old", "first", "last", "next", "returns", "return", "given",
    "without", "which", "what", "how", "why", "where", "who", "whose", "them",
    "they", "we", "you", "our", "your", "their", "there", "here",
}


# ── Is the project's own prose still TRUE? ───────────────────────────────────
# A README or an agent-instruction file is sometimes the best definition there
# is — the authors' own sentence, written for exactly this question. It is also
# sometimes aspirational, or two rewrites out of date, in which case quoting it
# produces a confident and WRONG answer.
#
# Neither "always trust docs" nor "never trust docs" is right, and both are
# guesses about a repo we have not seen. So the document is CHECKED against the
# code: does the vocabulary it uses actually occur in this codebase, and has it
# been maintained alongside the code? A description of this software will talk
# about the things this software contains. One that has drifted will not.

_DOC_CANDIDATES = ("README.md", "readme.md", "README.rst", "README.txt", "README",
                   "CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md", "docs/README.md")
_SKIP_LINE = ("#", ">", "|", "---", "===", "```", "!", "[!", "<",
              # reStructuredText: directives (.. image::) and their options (:target:)
              "..", ":", "~~~", "***")
# There is deliberately no acceptance threshold here any more. One existed
# (0.34) and it could not work at any value: measured on real repositories,
# fabricated descriptions scored 0.71-0.88 while a genuine README scored 0.86,
# so no cut point admits the true document without admitting the false ones.
# See `project_statement` — documentation is now reported, not adjudicated.


def _code_vocabulary(ev: dict) -> set:
    """Every meaningful word this codebase uses about itself — across ALL of it.

    Read from the whole index, not from the handful of capabilities the summary
    happens to quote. Measuring a document against a SAMPLE of the code made an
    accurate README look unrelated: the words it shares were simply in the part
    that was not sampled, and a small project could never clear the bar at all.
    """
    vocab: set = set()
    for cap in (ev.get("capabilities") or []):
        vocab.add((cap.get("subsystem") or "").lower())
    for r in (ev.get("routes") or []):
        for part in re.findall(r"[a-zA-Z]{4,}", r or ""):
            vocab.add(part.lower())
    try:
        from core import novgraph as cw
        con = cw._db()
        try:
            rows = con.execute(
                "SELECT name, summary, path FROM nodes WHERE codebase=?",
                (ev.get("codebase") or "",)).fetchall()
        finally:
            con.close()
    except Exception:
        rows = []
    for name, doc, path in rows:
        for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+", name or ""):
            if len(part) > 3:
                vocab.add(part.lower())
        for part in re.findall(r"[a-zA-Z]{4,}", Path(path or "").stem):
            vocab.add(part.lower())
        if doc and not doc.startswith(("py ·", "md ·", "html ·", "js ·")):
            for w in re.findall(r"[A-Za-z][A-Za-z_-]{3,}", doc):
                if w.lower() not in _STOP:
                    vocab.add(w.lower())
    return vocab


def _corroboration(text: str, vocab: set, *, min_words: int = 3) -> float:
    """How much of this prose is about THIS codebase, 0..1.

    `min_words` is 3 by default so a genuine one-clause claim ("Authenticates a
    user and returns a session token" — 4 content words) can still score. It was
    5 until this was also applied per-SENTENCE for claim-level filtering, where
    a 5-word floor zeroed out exactly the short, legitimate claims a whole
    paragraph rarely lacks — the same class of false negative this mechanism
    exists to avoid, from a different cause. Whole-document scoring stays safe
    at the lower floor because a short document is checked as one sentence.
    """
    words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z_-]{3,}", text or "")
             if w.lower() not in _STOP}
    if len(words) < min_words:
        return 0.0
    return len(words & vocab) / len(words)


def _unattested_terms(text: str, vocab: set, limit: int = 8) -> list[str]:
    """Words in a description that appear NOWHERE in this codebase — not in a
    symbol name, not in a file path, not in a docstring.

    The one check on documentation that survives being asked of an arbitrary
    codebase, because it reports a FACT ("this repo contains no sign of the
    word 'codec'") instead of scoring how true a claim is, which vocabulary
    statistics demonstrably cannot do. It also degrades honestly: for a language
    codewiki cannot yet parse into symbols, file and directory names still
    supply the vocabulary, so the check weakens rather than silently inverting.

    What an absence MEANS is left to the reader, who can tell a domain word from
    ordinary prose at a glance and does not need the algorithm to guess.
    """
    out: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z_-]{3,}", text or ""):
        lw = w.lower()
        if lw in _STOP or lw in vocab or lw in out:
            continue
        out.append(lw)
    return out[:limit]


_LINK_ONLY = re.compile(r"\[[^\]]*\]\([^)]*\)|https?://\S+|\*\*[^*]+\*\*")


def _first_prose(md: str, limit: int = 420) -> str:
    para: list[str] = []
    for raw in (md or "").splitlines():
        line = raw.strip()
        if not line:
            if para:
                break
            continue
        if len(line) >= 3 and set(line) <= set("=-~*^+#"):
            para = []            # an underline: what came before was a title
            continue
        if len(_LINK_ONLY.sub("", line).strip(" :-|*")) < 15:
            continue             # "**Documentation**: [url](url)" says nothing
        if line.startswith(_SKIP_LINE):
            if para:
                break
            continue
        para.append(line)
        if sum(len(x) for x in para) > limit:
            break
    text = " ".join(para).strip()
    return text if len(text) >= 40 else ""


def _doc_maintenance(root: Path, name: str) -> Optional[int]:
    """How many commits have landed since this document was last revised.

    This is the ONE question about documentation that can be answered for any
    repository in any language: not whether a claim is TRUE — lexical scoring
    demonstrably cannot decide that, which is why it was removed — but whether
    anyone has revisited the document while the code moved underneath it. A
    README untouched across four hundred commits is not a description of what
    shipped; it is a description of what was once planned. That is a measured
    fact, the same epistemic class as `_unattested_terms`, not a judgement.

    None = no evidence either way (not a git repo, untracked, or edited but not
    yet committed). Absence of evidence is NOT treated as a penalty: it ranks as
    'recently touched', which leaves the declared priority order in charge — the
    behaviour when git can tell us nothing is the behaviour we had before.
    """
    try:
        r = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%H", "--", name],
                           capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
        sha = r.stdout.strip() if r.returncode == 0 else ""
        if not sha:
            return None
        c = subprocess.run(["git", "-C", str(root), "rev-list", "--count", f"{sha}..HEAD"],
                           capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
        out = c.stdout.strip() if c.returncode == 0 else ""
        return int(out) if out.isdigit() else None
    except Exception:
        return None


def project_statement(root: str | Path, ev: dict) -> dict:
    """The project's own description of itself — REPORTED, never authoritative.

    This used to DECIDE the definition: whichever document scored highest on
    vocabulary overlap replaced everything the graph had measured. Measured
    across repos, that test cannot do the job it was asked to do. It checks
    whether a sentence's WORDS occur somewhere in the codebase, not whether its
    CLAIM is true — and a large codebase's vocabulary contains nearly every
    ordinary word, so invented descriptions assembled from a project's own nouns
    ("a compiler that lowers source text into machine instructions") scored
    0.71-0.88 against a 0.34 bar, above the repo's real README at 0.86. No
    threshold separates them, because the quantity does not vary with truth.
    Worse, the score is a share of the CLAIM's own words, so it rises as a
    sentence gets shorter and more generic — the exact shape of stale
    positioning, which therefore won every contest it entered.

    Validating prose by lexical statistics was the wrong instrument, so it is
    gone rather than retuned. Documentation is quoted as a CLAIM beside the
    definition composed from the code, annotated with the one thing that can be
    checked for any codebase in any language: which of its terms appear nowhere
    in this repository at all. Divergence is shown, never silently resolved.

    Returns {text, source, attested, unattested} or {}.
    """
    root = Path(root)
    vocab = _code_vocabulary(ev)
    # Below a handful of words there is nothing to judge a document against —
    # but the old floor of 20 rejected every small project outright, which is
    # exactly where a short accurate README is most likely to be the best
    # description available.
    if len(vocab) < 8:
        return {}

    candidates: list[tuple[str, str]] = []
    try:
        pyproject = root / "pyproject.toml"
        if pyproject.exists():
            m = re.search(r"""^\s*description\s*=\s*["'](.+?)["']""",
                          pyproject.read_text(encoding="utf-8", errors="replace"), re.M)
            if m:
                candidates.append((m.group(1).strip(), "pyproject.toml"))
    except Exception:
        pass
    try:
        pkg = root / "package.json"
        if pkg.exists():
            desc = (json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
                    .get("description") or "").strip()
            if desc:
                candidates.append((desc, "package.json"))
    except Exception:
        pass
    # De-duplicated by FILE IDENTITY, not by the name we happened to ask for.
    # _DOC_CANDIDATES lists both README.md and readme.md for case-sensitive
    # filesystems; on Windows those are one file, so the same document entered
    # twice. That mattered once ranking arrived: git is case-sensitive even when
    # the filesystem is not, so `git log -- readme.md` reports nothing for a file
    # tracked as README.md, and the phantom duplicate scored 'no evidence' and
    # outranked the real entry it was a copy of.
    seen: set = set()
    for name in _DOC_CANDIDATES:
        try:
            f = root / name
            if not f.exists():
                continue
            ident = os.path.normcase(str(f.resolve()))
            if ident in seen:
                continue
            seen.add(ident)
            text = _first_prose(f.read_text(encoding="utf-8", errors="replace"))
            if text:
                candidates.append((text, name))
        except Exception:
            continue

    usable = [(t, src) for t, src in candidates if len(t) >= 30]
    if not usable:
        return {}
    # Ranked by MAINTENANCE, which is measurable, rather than by vocabulary
    # overlap, which is not. Overlap was removed because the score rises as a
    # sentence gets shorter and vaguer, so the most content-free candidate won.
    # But what replaced it — first in the declared filename order — was a silent
    # bet with no evidence behind it at all, and it bet on the worst horse:
    # README.md is hardcoded first, and a README is the document most likely to
    # be stale in any repository, written once at the start and rarely revised.
    #
    # CAUGHT LIVE, in this very repo: README.md still called the project "a
    # high-fidelity interactive prototype of the Novaya browser frontend" and
    # was quoted as the project's self-description, while CLAUDE.md and
    # AGENTS.md — both current, both maintained — lost on filename position.
    # Codewiki exists to stop exactly that from reaching a reader.
    #
    # Sorting is STABLE, so documents git can say nothing about keep the
    # declared priority order among themselves.
    ranked = sorted(((t, s, _doc_maintenance(root, s)) for t, s in usable),
                    key=lambda r: r[2] if r[2] is not None else 0)
    text, src, since = ranked[0]
    return {"text": text.strip(), "source": src, "commits_since": since,
            "attested": round(_corroboration(text, vocab), 2),
            "unattested": _unattested_terms(text, vocab)}


def _surface_kind(ev: dict) -> str:
    """What kind of thing this is, from how it is reached. Structural, so it
    holds for any language: something with an addressable surface is a service,
    something with runnable entry points is a tool, and something with neither
    exists to be imported."""
    if (ev.get("n_routes") or 0) > 0:
        return "service"
    if ev.get("entry_points"):
        return "tool"
    return "library"


def _subject_terms(ev: dict, k: int = 5) -> list[str]:
    """The vocabulary the code uses about itself — what the project is ABOUT.

    A term qualifies by appearing in two different REGISTERS: in what the code
    NAMES things (symbols, files, directories) and in how it DESCRIBES them
    (docstrings). Prose alone is mostly ordinary English — "single", "element",
    "return"; names alone include mechanical scaffolding. The intersection is
    the domain vocabulary, and the codebase votes for its own subject twice
    without any dictionary, domain list or language knowledge.

    That idea was already here; what was wrong was the SAMPLE. It read the
    handful of capabilities the summary happens to quote — about forty
    docstrings — which is far too little to separate a subject from common
    English, so a codebase about agents and knowledge graphs described its
    concerns as "file, user, element". It now reads the whole index.

    Two exclusions, both derived rather than listed. Test paths, because test
    code describes how software is VERIFIED, not what it is for — the same
    reason the capability queries exclude them. And the project's OWN NAME,
    which appears in every identifier and says nothing about function; it is
    taken from this codebase's own display name, so it holds for a repo nobody
    has seen.

    Degrades rather than inverts: where codewiki cannot yet parse a language
    into symbols and docstrings, file and directory names still supply the
    ranking, so the terms get weaker instead of wrong.
    """
    from collections import Counter
    from core import novgraph as cw

    key = ev.get("codebase") or ""
    ident: Counter = Counter()
    prose: Counter = Counter()
    try:
        con = cw._db()
        try:
            # Paths counted once per FILE, not once per symbol inside it, so a
            # large directory does not outvote the subject by sheer size.
            # Names the LANGUAGE mandates are not names the project chose, so
            # they say nothing about its subject: every Python package has an
            # __init__, so counting it ranks "init" alongside the domain. Only
            # chosen names are evidence of what a codebase is about.
            for (path,) in con.execute(
                    "SELECT DISTINCT n.path FROM nodes n WHERE n.codebase=? "
                    "AND n.path IS NOT NULL" + cw._NOT_TEST, (key,)):
                for comp in re.split(r"[/\\]", str(path or "")):
                    if comp.startswith("__"):
                        continue
                    for part in re.findall(r"[a-zA-Z]{4,}", comp):
                        ident[part.lower()] += 1
            for name, doc in con.execute(
                    "SELECT n.name, n.summary FROM nodes n WHERE n.codebase=? "
                    "AND n.kind!='file'" + cw._NOT_TEST, (key,)):
                # A method is stored qualified ("Session.__init__"), so the
                # convention to skip sits at the END of the name, not its start.
                if not (name or "").split(".")[-1].startswith("__"):
                    for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+", name or ""):
                        if len(part) > 3:
                            ident[part.lower()] += 1
                if doc and not doc.startswith(("py ·", "md ·", "html ·", "js ·")):
                    for w in re.findall(r"[A-Za-z][A-Za-z_-]{3,}", doc):
                        lw = w.lower()
                        if lw not in _STOP:
                            prose[lw] += 1
        finally:
            con.close()
    except Exception:
        return []

    own = {w.lower() for w in re.findall(r"[A-Za-z]{3,}",
                                        f"{ev.get('display') or ''} {Path(key).name}")}

    def _stem(w: str) -> str:
        """Collapse a plural onto its singular. 'agent' and 'agents' are one
        concern, and listing both spends half the sentence saying it twice."""
        if w.endswith("ies") and len(w) > 4:
            return w[:-3] + "y"
        if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3:
            return w[:-1]
        return w

    def _pick(pool) -> list[str]:
        out, seen = [], set()
        for w, _n in pool:
            if w in own or w in _STOP:
                continue
            s = _stem(w)
            if s in seen:
                continue          # a variant of this concern is already listed
            seen.add(s)
            out.append(w)
            if len(out) >= k:
                break
        return out

    ranked = _pick([(w, n) for w, n in ident.most_common() if w in prose])
    if not ranked:      # no usable docstrings (a language we cannot parse yet)
        ranked = _pick(ident.most_common())
    return ranked


def _base_verb(phrase: str) -> str:
    """Put a leading third-person verb into its base form.

    Docstring mood is not consistent across codebases — "Run a command" and
    "Runs a command" are both common — and "It can runs a command" is wrong.
    Only the first word is touched, and only when stripping the inflection is
    safe: endings like -us, -ss and -is are nouns far more often than verbs
    ("Status", "Address", "Analysis"), so they are left alone.
    """
    parts = (phrase or "").split(" ", 1)
    head = parts[0]
    if len(head) < 4 or not head.isalpha() or not head.lower().endswith("s"):
        return phrase
    low = head.lower()
    if low.endswith(("ss", "us", "is")):
        return phrase
    if low.endswith("ies"):
        base = head[:-3] + "y"
    elif low.endswith(("shes", "ches", "xes", "zes", "sses")):
        base = head[:-2]
    else:
        base = head[:-1]
    return base + (" " + parts[1] if len(parts) > 1 else "")


def _usable_phrase(doc: str) -> str:
    """A docstring clause that can stand inside a sentence, or ''.

    Not every docstring is prose. Some head a list ("full write pipeline:"),
    some open with a bracket, some are a single word. Dropping those is what
    keeps the definition reading like language instead of like fragments
    stitched together — and it needs no knowledge of the project to decide.
    """
    text = (doc or "").strip()
    if not text:
        return ""
    text = text.split(" — ")[0].split(". ")[0].strip().rstrip(".")
    if len(text) < 14 or " " not in text:
        return ""
    if text.endswith((":", ",", "-")):          # heads a list, not a statement
        return ""
    if text[0] in "([{<*-":                     # a fragment or a signature
        return ""
    if text.count("(") != text.count(")"):      # truncated mid-parenthesis
        return ""
    return text[:95]


def _system_core(ev: dict) -> tuple[list[str], list[tuple]]:
    """What the SYSTEM does, from what the whole codebase depends on.

    The per-part view answers "what is in this folder". A reader asking what the
    software does needs what it leans on hardest, ranked across everything —
    otherwise the summary is a stack of file descriptions and the purpose of the
    whole is never stated. Emergent from the call graph, not assembled by hand.
    """
    actions, things = [], []
    for c in (ev.get("core_capabilities") or []):
        phrase = _usable_phrase(c.get("does") or "")
        if not phrase:
            continue
        if c.get("kind") in ("function", "method"):
            actions.append(phrase)
        else:
            things.append((c.get("name") or "", phrase))
    return actions, things


def _actions_and_things(ev: dict) -> tuple[list[str], list[str]]:
    """What it DOES and what it is MADE OF.

    Uses a distinction every language shares rather than any project's
    conventions: a function or method describes an action, a class describes a
    thing. Reading them apart is what stops the definition saying "it exists to
    synchronous keyed store" — a noun phrase pressed into a verb's slot.
    """
    actions, things = [], []
    for cap in (ev.get("capabilities") or []):
        for d in cap.get("provides") or []:
            phrase = _usable_phrase(d.get("does") or "")
            if not phrase:
                continue
            if d.get("kind") in ("function", "method"):
                actions.append(phrase)
            else:
                things.append((d.get("name") or "", phrase))
    return actions, things


def infer_definition(ev: dict) -> str:
    """One or two sentences: what this project is, composed from the CODE.

    Always composed — a document can no longer supply this. It used to: any
    documentation clearing a vocabulary-overlap bar was returned verbatim and
    everything measured below was never reached. That put the summary's opening
    sentence at the mercy of whichever file happened to contain the shortest,
    most generic self-description, which is precisely the sentence most likely
    to be out of date, because positioning drifts while code is what actually
    got built.

    The authors' own words are still shown — as a quoted claim, next to this,
    with the terms the repository has no sign of. Saying both is honest about a
    disagreement that a score cannot settle; replacing one with the other is
    not.
    """
    name = ev.get("display") or "This project"
    kind = _surface_kind(ev)
    # Whole-system first; fall back to the per-part view on a codebase too small
    # or too undocumented to have a measurable core.
    actions, things = _system_core(ev)
    if not actions and not things:
        actions, things = _actions_and_things(ev)
    terms = _subject_terms(ev)
    doing = ev.get("characteristic_actions") or []

    if kind == "service":
        opening = (f"{name} is a service: other software reaches it through "
                   f"{_plural(ev.get('n_routes', 0), 'endpoint')}")
    elif kind == "tool":
        opening = f"{name} is a program that is run directly"
    else:
        opening = f"{name} is a library that other code builds on"
    if terms:
        opening += f", and the concerns running through it are {_join(terms[:4])}"
    sentences = [opening.rstrip(".") + "."]
    # What the codebase spends itself doing, counted across every action in it.
    if doing:
        sentences.append("Most of what it does is " + _join(doing[:4]) + ".")

    # What it does — verbs only, so the sentence reads as an action.
    if actions:
        # Rank by whether an action mentions the project's own concerns: a
        # utility ("JSON-encode a string") describes the plumbing, a domain
        # action describes the software. No hand-picked list involved — the
        # ranking uses the vocabulary the codebase already voted for.
        if terms:
            actions.sort(key=lambda a: -sum(t in a.lower() for t in terms))
        # Docstrings are written in the imperative ("Run a command"), so "It" +
        # docstring is ungrammatical; "It can" fits that mood exactly.
        sentences.append("It can " + _join([_lower_first(_base_verb(a)) for a in actions[:3]],
                                           final=" and ") + ".")
    # What it is built out of — named things, so a reader knows the nouns.
    if things:
        named = [f"{n} ({_lower_first(p)})" for n, p in things[:3] if n]
        if named:
            sentences.append("Its main pieces are " + _join(named) + ".")
    return " ".join(sentences)


def _lower_first(t: str) -> str:
    return (t[0].lower() + t[1:]) if t and t[0].isupper() and not t[1:2].isupper() else t


def _join(items: list[str], final: str = " and ") -> str:
    items = [i for i in items if i]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + final + items[-1]


# ── the derived write-up (always available, no model needed) ─────────────────

def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _route_families(routes: list, limit: int = 6) -> list:
    """Endpoints grouped by their first meaningful segment.

    Six paths sampled out of seventy-eight ("/", "/api/activity", ...) is a
    slice of data; "codewiki (13), auth (10), approvals (3)" is an answer about
    what the surface is FOR. The grouping is positional, so it needs no
    knowledge of any routing framework and holds for any scheme.
    """
    fam: dict = {}
    for r in routes or []:
        parts = [p for p in str(r).strip("/").split("/")
                 if p and not p.startswith(("{", ":", "<"))]
        if not parts:
            continue
        nm = parts[1] if parts[0] in ("api", "v1") and len(parts) > 1 else parts[0]
        if nm:
            fam[nm] = fam.get(nm, 0) + 1
    return sorted(fam.items(), key=lambda kv: -kv[1])[:limit]


def _recurring_intent(recent: list, k: int = 3) -> list:
    """What the recorded work keeps being ABOUT.

    Purpose is not in the code — code states what, never why. It is in why the
    code kept changing, which is the one thing this system stores that git does
    not. Counted ONCE PER CHANGE: a word repeated inside a single commit message
    is that commit being emphatic, not a theme of the project, and counting
    every occurrence surfaced "real" from one subject line.
    """
    from collections import Counter
    words: Counter = Counter()
    for r in recent or []:
        blob = f"{r.get('why') or ''} {r.get('intent') or ''} {r.get('subject') or ''}"
        for w in set(re.findall(r"[A-Za-z][A-Za-z-]{3,}", blob.lower())):
            if w not in _STOP and w not in _COMMIT_VERBS:
                words[w] += 1
    return [w for w, n in words.most_common(30) if n >= 2][:k]


# How commit messages are WRITTEN, in any project about anything: they open on
# an imperative. "Make the cap real", "Add a gate", "Fix the leak" — the verb is
# a convention of the medium, not a subject of the work, and it recurs across
# every change precisely because it is a convention. Same class as
# _NOT_AN_OPERATION in the engine: a rule about prose, not about a domain.
_COMMIT_VERBS = {
    "make", "makes", "made", "add", "adds", "added", "fix", "fixes", "fixed",
    "use", "uses", "used", "turn", "turns", "move", "moves", "moved", "keep",
    "keeps", "stop", "stops", "remove", "removes", "removed", "update",
    "updates", "updated", "change", "changes", "changed", "become", "becomes",
    "rename", "renames", "renamed", "drop", "drops", "dropped", "give", "gives",
    "let", "lets", "put", "puts", "set", "sets", "get", "gets",
}


def _short_ref(node_id: str) -> str:
    """'a/b/mod.py#Thing' -> 'Thing'; 'a/b/mod.py' -> 'mod.py'."""
    s = str(node_id or "")
    return s.split("#")[-1] if "#" in s else s.split("/")[-1]


def derive(ev: dict) -> str:
    """Three questions, in the order a reader actually asks them: why this
    exists, what it does, and how it does it.

    The version before this emitted eight sections of inventory — a definition,
    an endpoint sample, a dependency ranking, one listing per folder, recent
    commit subjects, the document quote, and counts. Each section was
    individually defensible and the whole was unreadable, because it was
    optimised to state every measured fact rather than to answer anything.

    Written from what LIVENESS says is still alive. Ranking by dependents alone
    opened this repository's own summary with `Atlas.write` — a symbol untouched
    in 42 of its 43 commits and named by no recorded change — because 59 things
    still imported it. What is imported most and what a codebase currently IS
    are different questions.
    """
    name = ev.get("display") or "This codebase"
    out: list[str] = []
    st = ev.get("statement") or {}
    since = st.get("commits_since")

    # ── 1. WHY IT EXISTS ────────────────────────────────────────────────────
    # A document may LEAD only when git positively confirms it is maintained.
    # The old rule banned documents from the definition outright and was right
    # to, because staleness was undetectable — a fossil README opened this very
    # repo's summary. It is detectable now, so the ban becomes a burden of
    # proof: no evidence of maintenance, no lead. Silence still means the code
    # decides, which is exactly the previous behaviour.
    #
    # The budget is a QUANTILE of the repo's own history, never a fixed number
    # of commits: 25 commits is ancient in a young project and this morning in
    # an old one.
    scanned = (ev.get("liveness") or {}).get("commits_scanned") or 0
    budget = max(5, int(scanned * 0.25)) if scanned else 5
    doc_leads = bool(st.get("text")) and since is not None and since <= budget
    if doc_leads:
        out.append(f"{name} — {st['text'].rstrip('.')}. "
                   f"(Its own {st['source']}, revised {since} commits ago.)")
    else:
        out.append(infer_definition(ev))

    themes = _recurring_intent(ev.get("recent"))
    if themes:
        # The change count belongs to the scale line at the end; stating it here
        # too made the same fact appear twice in one page.
        out.append("The work recorded in it keeps returning to " + _join(themes) + ".")

    # ── 2. WHAT IT DOES ─────────────────────────────────────────────────────
    doing: list[str] = []
    fams = _route_families(ev.get("routes"))
    if fams and ev.get("n_routes"):
        doing.append(f"It answers on {_plural(ev['n_routes'], 'endpoint')}, grouped as "
                     + _join([f"{n} ({c})" for n, c in fams]) + ".")
    # live_core is core_capabilities re-ranked by liveness; the plain list is the
    # fallback for a caller that never computed it, and per-subsystem provides
    # is the fallback for a codebase with no ranked core at all.
    live = [c for c in (ev.get("live_core") or ev.get("core_capabilities") or [])
            if _usable_phrase(c.get("does") or "")]
    if not live:
        for cap in (ev.get("capabilities") or [])[:3]:
            live.extend(d for d in (cap.get("provides") or [])
                        if _usable_phrase(d.get("does") or ""))
    if live:
        # Docstrings stay verbatim: lowercasing turned "ordered NavigationSteps"
        # into "ordered navigationsteps" and mangled every identifier it touched.
        doing.append("The parts still being worked on do this: "
                     + "; ".join(f"{c['name']} — {_usable_phrase(c['does'])}"
                                 for c in live[:4]) + ".")
    elif len(ev.get("entry_points") or []) in (1, 2):
        doing.append("It is entered through " + _join(ev["entry_points"]) + ".")
    if doing:
        out.append(" ".join(doing))

    # ── 3. HOW IT DOES IT ───────────────────────────────────────────────────
    how: list[str] = []
    subs = ev.get("subsystems") or []
    if subs:
        how.append("It is organised as " + _join(
            [f"{s.get('name')} ({_plural(s.get('size', 0), 'file')}, around "
             f"{s.get('hub')})" for s in subs[:3] if s.get("name")]) + ".")
    # The SEMANTIC relations — inferred, not parsed. "X orchestrates Y" is
    # mechanism stated in words a reader already has; the import graph is only
    # topology. These were computed and then never read by anything.
    rel = ev.get("inferred_relations") or []
    if rel:
        seen: set = set()
        phrases = []
        for r in rel:
            v = str(r.get("type", "")).replace("_", " ")
            pair = (_short_ref(r.get("src")), v, _short_ref(r.get("dst")))
            if v and pair not in seen:
                seen.add(pair)
                phrases.append(f"{pair[0]} {v} {pair[2]}")
            if len(phrases) >= 3:
                break
        if phrases:
            how.append("Relations the parser cannot see were inferred: "
                       + _join(phrases) + ".")
    if how:
        out.append(" ".join(how))

    # ── what is present but no longer worked on ─────────────────────────────
    # Reported, never silently dropped. That a large share of a repository is
    # no longer maintained is a true and useful fact about it, and nothing else
    # in this system tells anyone.
    lv = ev.get("liveness") or {}
    if lv.get("n_scored") and lv.get("n_vestigial"):
        pct = round(100 * lv["n_vestigial"] / lv["n_scored"])
        if pct >= 10:
            out.append(f"{pct}% of the indexed files ({lv['n_vestigial']} of "
                       f"{lv['n_scored']}) have not been revised in recent history "
                       "and are named by no recorded change — present, but not "
                       "where the work is.")

    # 4. What the project SAYS about itself — quoted, attributed, and placed
    #    after the measured account rather than in front of it. Documentation
    #    used to occupy the opening sentence outright; it earns a hearing, not
    #    authority, because prose drifts while the code is what shipped. The
    #    unattested terms are the disagreement made visible: no verdict, just
    #    the words this repository contains no sign of, for a reader who can
    #    judge in a second what no score could.
    if st.get("text"):
        # How long the document has gone unrevised is stated beside the quote.
        # A reader cannot weigh a claim without knowing whether anyone has
        # looked at it since the code moved, and that is the one thing about a
        # document that can actually be measured.
        #
        # When the document already opened the summary it is not quoted twice —
        # but the terms this repository has no sign of are still named, because
        # that check is what keeps a promoted document honest.
        line = ""
        if not doc_leads:
            age = f", last revised {since} commits ago" if since else ""
            line = (f"The project describes itself as: \"{st['text'].rstrip('.')}\" "
                    f"({st['source']}{age}).")
        missing = st.get("unattested") or []
        if missing:
            line += ((" " if line else "")
                     + "Nothing in this codebase uses the term"
                     + ("s " if len(missing) > 1 else " ")
                     + _join(missing[:6]) + ".")
        if line:
            out.append(line)

    # 5. Scale, last and briefly — context, not the headline.
    if ev.get("files"):
        langs = ev.get("languages") or []
        main_lang = langs[0][0].lstrip(".") if langs else ""
        out.append(f"It is {_plural(ev['files'], 'file')} "
                   f"({main_lang or 'mixed'}) with {_plural(ev.get('symbols', 0), 'symbol')}"
                   + (f", and {_plural(ev.get('recorded_changes', 0), 'change')} carry "
                      "recorded reasoning." if ev.get("recorded_changes") else "."))

    st = ev.get("staleness") or {}
    if st.get("stale"):
        from core import novgraph as cw
        # Report the drift, but only advise a manual reindex if one is not
        # already running — the rebuild is usually happening in another process
        # by the time this renders.
        line = cw.describe_staleness(
            st, refreshing=cw.refresh_in_flight(ev.get("codebase") or ""))
        if line:
            out.append(line)
    return "\n\n".join(x for x in out if x)


# ── the written summary (model, when one is assigned) ───────────────────────

_PROMPT = """Explain what this software DOES — the orientation page a new engineer
and an AI agent both read first.

Everything below was taken from the code itself: the docstrings its classes and
functions carry, the endpoints it exposes, and the reasoning recorded behind its
recent changes.

Write about FUNCTION:
- What is this system for? What can it do, and what does it not do?
- What are its main parts, and what is each responsible for?
- How does work flow through it?

Do NOT describe the codebase as a graph. No file counts, no dependency counts,
no "N subsystems" — a reader wants to know what the software does, not its shape.
Use only what the evidence supports; if something is unknown, leave it out rather
than guess. Prose, 4-6 short paragraphs, no headings, no preamble.

EVIDENCE
{evidence}
"""


def _evidence_for_prompt(ev: dict) -> str:
    trimmed = {
        "name": ev.get("display"),
        # WHAT IT DOES, first and in its own words. The prompt asks for function
        # and was handed nothing but shape — hubs, layers, cycles — so the model
        # had to infer purpose from folder names and guessed. These are the
        # docstrings of what the codebase leans on hardest, which is the same
        # evidence the derived text is built from.
        "what_it_leans_on_most": [{"name": c.get("name"), "does": c.get("does"),
                                   "depended_on_by": c.get("depended_on")}
                                  for c in (ev.get("core_capabilities") or [])[:10]],
        "operations_it_repeats": ev.get("characteristic_actions"),
        "exposed_surface": (ev.get("routes") or [])[:20],
        "entry_points": ev.get("entry_points"),
        "files": ev.get("files"), "symbols": ev.get("symbols"),
        "languages": ev.get("languages"),
        "dependency_links": ev.get("dep_edges"),
        "subsystems": [{"name": s.get("name"), "files": s.get("size"),
                        "centre": s.get("hub")} for s in (ev.get("subsystems") or [])[:8]],
        "load_bearing": [{"file": h.get("path"), "dependents": h.get("in_deg")}
                         for h in (ev.get("hubs") or [])[:8]],
        "orchestrators": [{"file": o.get("path"), "depends_on": o.get("out_deg")}
                          for o in (ev.get("orchestrators") or [])[:5]],
        "dependency_layers": len(ev.get("layers") or []),
        "cycles": [{"size": c.get("size"), "files": (c.get("files") or [])[:4]}
                   for c in (ev.get("cycles") or [])[:3]],
        "changes_with_recorded_reasoning": ev.get("recorded_changes"),
        "recent_work": [{"intent": r.get("intent") or r.get("subject"),
                         "why": (r.get("why") or "")[:200]}
                        for r in (ev.get("recent") or [])[:8]],
    }
    return json.dumps(trimmed, indent=1, default=str)


def _is_complete_prose(prose: Optional[str]) -> bool:
    """Whether a generation is whole enough to become the stored summary.

    Length was the only gate, and length cannot see a truncated generation. The
    live summary in this repo was stored ending mid-sentence — "Agents
    themselves" — and every agent that read it got a fragment presented as the
    canonical account of the codebase. A summary is DURABLE: it is written once
    and read many times, often by something that cannot tell it is broken, so
    the check belongs at the write rather than at each read.

    A finished paragraph ends on terminal punctuation. That is weaker than the
    provider's finish_reason, which would say outright that the cap was hit —
    but finish_reason is not on the router's return contract today, and this
    catches the observed failure without widening that seam.
    """
    t = (prose or "").strip()
    return len(t) > 120 and t.endswith((".", "!", "?", '"', "”", ")", "`"))


async def compose(codebase: Optional[str] = None, router=None,
                  explicit: bool = False) -> dict:
    """Write (or rewrite) the summary. Returns {text, source, stale}.

    Falls back to the derived write-up whenever no model is assigned or the call
    fails — the summary is a feature of the graph, not of having an API key.

    `explicit` marks a rewrite the USER asked for (`--refresh`, the dashboard
    button). Only that may replace written prose with the derived fallback; see
    the guard below.
    """
    from core import novgraph as cw
    key, _ = cw._resolve_codebase(codebase)
    ev = cw.summary_evidence(key)
    ev["statement"] = project_statement(ev.get("root") or key, ev)
    derived = derive(ev)

    text, source = derived, "derived"
    if router is not None:
        try:
            prose = await _write(router, _PROMPT.format(evidence=_evidence_for_prompt(ev)))
            if _is_complete_prose(prose):
                text, source = prose.strip(), "model"
            elif prose:
                log.debug("[codewiki] summary generation rejected as incomplete "
                          "(%d chars), using derived", len(prose.strip()))
        except Exception as exc:
            log.debug("[codewiki] summary model call failed, using derived: %s", exc)

    # Never let a free derived pass overwrite written prose. The CLI has no
    # router, so every `novgraph summary` produces the fallback — and this guard
    # used to also require the index to be perfectly fresh, which inverted it:
    # drift is the NORMAL state of a codebase someone is working in, so the
    # protection switched off in exactly the conditions it existed for, and one
    # ordinary CLI read replaced the written summary with the template.
    # Staleness is not the question. Whether a human asked for a rewrite is.
    prior = load(key)
    if source == "derived" and prior and prior.get("source") == "model" and not explicit:
        return {"codebase": key, "text": prior["text"], "source": "model",
                "stale": is_stale(key, ev), "evidence": ev}

    store(key, text, source, ev)
    return {"codebase": key, "text": text, "source": source, "stale": False,
            "evidence": ev}


async def _write(router, prompt: str) -> str:
    """One completion through the dashboard-assigned Knowledge-Graph model, the
    same path every other codewiki synthesis uses."""
    msgs = [{"role": "user", "content": prompt}]
    try:
        from core import byok_vault
        mid = byok_vault.get_role_model("codewiki")
        if mid:
            rec = byok_vault.get_key(mid)
            if rec and rec.get("api_key"):
                text, _m, _t = await router.complete_direct(
                    rec.get("provider", ""), rec.get("model", "") or mid,
                    rec["api_key"], msgs, temperature=0.2,
                    max_tokens=_MAX_PROSE_TOKENS, base_url=rec.get("base_url", ""))
                return text or ""
    except Exception as exc:
        log.debug("[codewiki] assigned summary model unavailable: %s", exc)
    text, _model, _tok = await router.complete(
        "tier_2_standard", msgs, temperature=0.2, max_tokens=_MAX_PROSE_TOKENS)
    return text or ""


def read(codebase: Optional[str] = None) -> dict:
    """The stored summary plus whether it still describes the current code. Never
    generates — reading must not cost a model call or block on the network."""
    from core import novgraph as cw
    key, _ = cw._resolve_codebase(codebase)
    saved = load(key)
    if not saved:
        return {"codebase": key, "text": "", "source": "", "stale": True,
                "exists": False}
    return {"codebase": key, "text": saved["text"], "source": saved["source"],
            "made_at": saved.get("made_at", 0), "exists": True,
            "stale": is_stale(key)}

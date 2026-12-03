"""core/novgraph.py:search_structure — limit clamping and LIKE-escaping.

WHY THIS EXISTS. Found by rigorously testing novgraph_search live: a negative
limit reached search_structure unclamped and SQLite treats `LIMIT -5` as "no
limit at all", so a caller asking for a handful of results got every matching
row instead. limit=0 had the opposite problem on the hosted side (see
test_hosted_search.py) but was at least honest here — SQLite's `LIMIT 0`
really does mean zero rows, which this file's fix now also guarantees by
clamping the floor to 1, matching the convention gateway/hosted_store.py's
find() already used. There was also no ceiling: limit=999999 returned the
entire matching set, the opposite of the "pull small, never dump the whole
graph" budget this engine is supposed to run on.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import novgraph as cw


def test_clamp_limit_floors_negative_and_zero_to_one():
    assert cw._clamp_limit(-5) == 1
    assert cw._clamp_limit(0) == 1
    assert cw._clamp_limit(1) == 1


def test_clamp_limit_caps_an_excessive_request():
    assert cw._clamp_limit(999_999) == cw.SEARCH_MAX_LIMIT
    assert cw._clamp_limit(cw.SEARCH_MAX_LIMIT) == cw.SEARCH_MAX_LIMIT
    assert cw._clamp_limit(cw.SEARCH_MAX_LIMIT - 1) == cw.SEARCH_MAX_LIMIT - 1


def test_clamp_limit_survives_a_non_numeric_value():
    """A tool arg arriving as the wrong type must degrade to the ordinary
    default, not crash the whole search call."""
    assert cw._clamp_limit(None) == 12
    assert cw._clamp_limit("not a number") == 12


def test_escape_like_neutralises_percent_and_underscore():
    assert cw._escape_like("100%") == "100\\%"
    assert cw._escape_like("my_func") == "my\\_func"
    assert cw._escape_like("a\\b") == "a\\\\b"
    # Order matters: escaping '%'/'_' before the backslash that escapes THEM
    # would double-escape the backslashes just inserted.
    assert cw._escape_like("50%_off") == "50\\%\\_off"


def test_search_structure_never_returns_more_than_the_cap(tmp_path):
    """End-to-end through the real FTS path against a live-indexed codebase,
    not just the pure clamp helper in isolation."""
    hits = cw.search_structure("def", codebase="AgentOS", limit=999_999)
    assert len(hits) <= cw.SEARCH_MAX_LIMIT


def test_search_structure_negative_limit_does_not_return_everything():
    unclamped_would_be = cw.search_structure("def", codebase="AgentOS", limit=cw.SEARCH_MAX_LIMIT)
    negative = cw.search_structure("def", codebase="AgentOS", limit=-1)
    assert len(negative) <= 1
    assert len(negative) < len(unclamped_would_be) or len(unclamped_would_be) <= 1

"""Shared test isolation: no test may read or write a real user's state."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_the_pushed_workspace():
    """The engine's active root and caches are process-global; reset them so a
    test that sets a workspace cannot leak into the next one."""
    from core import novgraph as _cw
    _cw.set_active_root(None)
    _cw._staleness_cache.clear()
    _cw._liveness_cache.clear()
    yield
    _cw.set_active_root(None)
    _cw._staleness_cache.clear()
    _cw._liveness_cache.clear()


@pytest.fixture(autouse=True)
def _isolate_codewiki_home(tmp_path_factory, monkeypatch):
    """Keep the graph database and identity out of the real ~/.codewiki."""
    monkeypatch.setenv("CODEWIKI_HOME", str(tmp_path_factory.mktemp("cwhome")))
    for var in ("NOVGRAPH_API_KEY", "CODEWIKI_API_KEY", "NOVGRAPH_API_BASE"):
        monkeypatch.delenv(var, raising=False)

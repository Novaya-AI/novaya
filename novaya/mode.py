"""Explicit backend selection for a workspace and an MCP process.

The mode file contains no credentials or repository contents. A running MCP
server captures its selection at startup; another terminal changing the default
cannot redirect that process to a different backend.
"""
from __future__ import annotations

import json
import os
import contextlib
import contextvars
from pathlib import Path

from . import credentials, workspace

HOSTED = "hosted"
SOVEREIGN = "sovereign"
MODES = (HOSTED, SOVEREIGN)
_bound = contextvars.ContextVar("novgraph_mode", default="")


class ModeError(ValueError):
    pass


def _path() -> Path:
    return credentials._home_dir() / "modes.json"


def _load() -> dict:
    try:
        value = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        # Preserve explicit selections from the earlier private preview.
        legacy = credentials._home_dir() / "mode.json"
        try:
            roots = json.loads(legacy.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise ModeError("Cannot read mode selection; refusing to assume hosted") from exc
        if not isinstance(roots, dict) or any(v not in MODES for v in roots.values()):
            raise ModeError("Invalid mode selection; refusing to assume hosted")
        return {"workspaces": roots}
    except (OSError, ValueError) as exc:
        raise ModeError("Cannot read mode selection; refusing to assume hosted") from exc
    if not isinstance(value, dict):
        raise ModeError("Invalid mode selection; refusing to assume hosted")
    return value


def _validate(value: str) -> str:
    value = (value or "").strip().lower()
    if value not in MODES:
        raise ModeError("mode must be hosted or sovereign")
    return value


def _key(root: Path) -> str:
    return workspace._key(workspace.root_for(root))


def configured(root: Path | None = None) -> str:
    """Persisted repository mode, unaffected by another process's overrides."""
    state = _load()
    roots = state.get("workspaces")
    if not isinstance(roots, dict):
        roots = {}
    return _validate(roots.get(_key(root or Path.cwd())) or state.get("default") or HOSTED)


def selected(root: Path | None = None) -> str:
    override = _bound.get() or os.environ.get("NOVGRAPH_MODE", "").strip()
    chosen = _validate(override) if override else configured(root)
    if chosen == SOVEREIGN and os.environ.get("NOVGRAPH_API_BASE", "").strip():
        raise ModeError("NOVGRAPH_API_BASE conflicts with sovereign mode; it selects a hosted graph API")
    return chosen


@contextlib.contextmanager
def bound(value: str):
    """Pin explicit CLI selection while generating an agent launch command."""
    token = _bound.set(_validate(value))
    try:
        yield
    finally:
        _bound.reset(token)


def override() -> str:
    return _bound.get()


def configure(value: str, root: Path | None = None, *, default: bool = False) -> None:
    chosen = _validate(value)
    state = _load()
    if default:
        state["default"] = chosen
    else:
        roots = state.get("workspaces")
        if not isinstance(roots, dict):
            roots = {}
        roots[_key(root or Path.cwd())] = chosen
        state["workspaces"] = roots
    target = _path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, target)


def bind_codebase(root: Path, codebase: str) -> None:
    state = _load()
    bindings = state.get("sovereign_codebases")
    if not isinstance(bindings, dict):
        bindings = {}
    bindings[_key(root)] = str(codebase)
    state["sovereign_codebases"] = bindings
    target = _path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, target)


def codebase_for(root: Path | None = None) -> str:
    bindings = _load().get("sovereign_codebases")
    if not isinstance(bindings, dict):
        return ""
    return str(bindings.get(_key(root or Path.cwd())) or "")


def bound_roots() -> list[tuple[Path, str]]:
    state = _load()
    roots = state.get("workspaces")
    bindings = state.get("sovereign_codebases")
    if not isinstance(roots, dict):
        return []
    if not isinstance(bindings, dict):
        bindings = {}
    return sorted((Path(path), str(bindings.get(path) or ""))
                  for path, value in roots.items()
                  if value == SOVEREIGN and Path(path).is_dir())

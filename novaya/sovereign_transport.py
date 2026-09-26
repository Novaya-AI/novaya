"""Loopback-only transport for the separately installed Sovereign runtime."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import credentials, transport

DEFAULT_BASE = "http://127.0.0.1:8791"
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def base_url() -> str:
    value = (os.environ.get("NOVGRAPH_SOVEREIGN_BASE") or DEFAULT_BASE).rstrip("/")
    parsed = urlsplit(value)
    if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1")
            or not parsed.port or parsed.username or parsed.password or parsed.path
            or parsed.query or parsed.fragment):
        raise transport.ApiError(0, "the Sovereign runtime URL must be a loopback HTTP origin")
    return value


def _token_path() -> Path:
    return credentials._home_dir() / "sovereign.token"


def _token() -> str:
    try:
        value = _token_path().read_text(encoding="ascii").strip()
    except OSError:
        value = ""
    if not value:
        raise transport.ApiError(0, "Sovereign runtime is not paired on this machine")
    return value


def request(method: str, path: str, payload: dict | None = None) -> dict:
    if not path.startswith("/v1/") or "?" in path or "#" in path:
        raise transport.ApiError(0, "invalid Sovereign runtime path")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": "Bearer " + _token(), "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base_url() + path, data=body, headers=headers, method=method)
    try:
        with _DIRECT.open(req, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", "")
        except (ValueError, AttributeError):
            detail = ""
        raise transport.ApiError(exc.code, str(detail or "Sovereign runtime rejected the request")) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise transport.ApiError(0, "cannot reach the local Sovereign runtime: " + str(exc)) from exc
    except ValueError as exc:
        raise transport.ApiError(0, "Sovereign runtime returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise transport.ApiError(0, "Sovereign runtime returned an invalid response")
    return result


def _catalog_path() -> Path:
    return credentials._home_dir() / "catalog-sovereign.json"


def cached_catalog() -> dict:
    try:
        value = json.loads(_catalog_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def catalog() -> dict:
    value = request("GET", "/v1/tools")
    previous = cached_catalog()
    target = _catalog_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    if previous != value:
        from . import sync
        sync.resync(value)
    return value


def call(name: str, args: dict | None = None) -> dict:
    name = name.replace("-", "_")
    if not name or not all(c.isalnum() or c == "_" for c in name):
        raise transport.ApiError(0, "invalid Sovereign tool name")
    return request("POST", "/v1/tools/" + name,
                   {**(args or {}), "_session": transport.SESSION.get("id") or "cli"})

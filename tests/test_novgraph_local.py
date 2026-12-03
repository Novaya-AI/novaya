"""Local mode: the client runs the engine in process, with no account or network."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from novaya import credentials, transport


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for var in ("NOVGRAPH_API_KEY", "CODEWIKI_API_KEY", "NOVGRAPH_MODE",
                "NOVGRAPH_API_BASE"):
        monkeypatch.delenv(var, raising=False)
    from core import novgraph as cw
    monkeypatch.setattr(cw, "_DB_PATH", tmp_path / "graph.db")
    return home


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "app" / "config.py").write_text(
        'def load(path):\n    """Read config."""\n    return open(path).read()\n',
        encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "Add config loader")
    (root / "app" / "main.py").write_text(
        "from app.config import load\n\ndef run():\n    return load('x')\n",
        encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "Add runner")
    return root


def test_no_key_means_the_local_engine():
    assert credentials.load() == transport.LOCAL_KEY
    assert "local engine" in credentials.source()


def test_hosted_mode_turns_the_local_fallback_off(monkeypatch):
    monkeypatch.setenv("NOVGRAPH_MODE", "hosted")
    assert credentials.load() == ""


def test_a_hosted_key_still_wins_unless_local_is_asked_for(monkeypatch):
    monkeypatch.setenv("NOVGRAPH_API_KEY", "cwk_example")
    assert credentials.load() == "cwk_example"
    monkeypatch.setenv("NOVGRAPH_MODE", "local")
    assert credentials.load() == transport.LOCAL_KEY


def test_the_catalog_comes_from_the_engine():
    doc = transport.catalog(transport.LOCAL_KEY)
    names = {t["function"]["name"] for t in doc["tools"]}
    assert {"novgraph_index", "novgraph_why", "novgraph_impact",
            "novgraph_record_why"} <= names
    assert "novgraph index" in doc["guidance"]


def test_index_then_query_with_no_network(repo, monkeypatch):
    monkeypatch.chdir(repo)
    from novaya import local
    report = local.index(repo)
    assert "Indexed" in report["text"]
    found = transport.call(transport.LOCAL_KEY, "novgraph_search", {"query": "load"})
    assert "app/config.py" in found["text"]
    listing = transport.call(transport.LOCAL_KEY, "novgraph_codebases", {})
    assert listing["codebases"][0]["codebase"] == report["codebase"]


def test_a_new_commit_is_answered_without_reindexing(repo, monkeypatch):
    monkeypatch.chdir(repo)
    from novaya import local
    local.index(repo)
    (repo / "app" / "store.py").write_text(
        "def save(path, text):\n    open(path, 'w').write(text)\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add store")
    found = transport.call(transport.LOCAL_KEY, "novgraph_search", {"query": "save"})
    assert "app/store.py" in found["text"]


def test_an_unknown_tool_is_a_404_not_a_crash():
    with pytest.raises(transport.ApiError) as err:
        transport.call(transport.LOCAL_KEY, "novgraph_nope", {})
    assert err.value.status == 404


def test_mcp_stdout_stays_json_while_the_engine_indexes(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    from novaya import mcp
    server = mcp.Server()
    text, failed = server.call("novgraph_index", {"root": str(repo)})
    assert not failed and "Indexed" in text
    assert capsys.readouterr().out == ""


def test_index_command_builds_the_local_graph(repo, capsys):
    from novaya import cli, local
    import argparse
    assert cli.cmd_index(argparse.Namespace(path=str(repo))) == 0
    assert "Indexed" in capsys.readouterr().out
    assert local.is_indexed(repo)


def test_index_is_a_registered_command():
    from novaya import cli
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "index" in buf.getvalue()


def test_local_setup_files_never_send_people_to_the_hosted_app(repo):
    from novaya import docs
    cat = {"tools": [], "guidance": ""}
    rules = docs.rules_md(cat)
    blueprint = docs.blueprint_md(cat, "")
    for text in (rules, blueprint):
        assert "app.trynovaya.com" not in text
    assert "local engine" in blueprint
    assert "novgraph index" in blueprint

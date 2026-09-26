"""Common installer selects a backend without treating its selector as a key."""
import warnings

import pytest

from novaya import cli, mode, transport


@pytest.mark.parametrize("argument", ["sovereign", "soverign", "Sovereign"])
def test_selector_is_not_a_credential(argument, tmp_path, monkeypatch):
    args = cli.build_parser().parse_args(["install", argument])
    monkeypatch.setattr(cli.workspace, "root_for", lambda start=None: tmp_path)
    seen = []
    monkeypatch.setattr(cli, "_install_sovereign",
                        lambda args, root, key: seen.append((root, key)) or 0)
    monkeypatch.setattr(cli.credentials, "store", lambda key: pytest.fail("stored selector"))
    assert cli.cmd_install(args) == 0
    assert seen == [(tmp_path, "")]


def test_selector_rejects_conflicting_mode(monkeypatch, capsys):
    args = cli.build_parser().parse_args(["install", "sovereign", "--mode", "hosted"])
    monkeypatch.setattr(cli, "_install_sovereign", lambda *a: pytest.fail("local setup"))
    assert cli.cmd_install(args) == 2
    assert "conflicts" in capsys.readouterr().err


def test_explicit_key_selects_hosted_even_in_sovereign_workspace(tmp_path, monkeypatch):
    args = cli.build_parser().parse_args(["install", "cw_0123456789abcdef0123456789abcdef"])
    monkeypatch.setattr(cli.workspace, "root_for", lambda start=None: tmp_path)
    monkeypatch.setattr(mode, "selected", lambda root=None: mode.SOVEREIGN)
    monkeypatch.setattr(cli, "_install_sovereign", lambda *a: pytest.fail("local setup"))
    monkeypatch.setattr(cli.credentials, "store", lambda key: {"loader": "test"})
    monkeypatch.setattr(cli.credentials, "load", lambda: "cw_0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(cli.credentials, "load_stored", lambda: "cw_0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(cli.credentials, "verify_separate_process", lambda: True)
    monkeypatch.setattr(cli.sync, "refresh", lambda key: {"tools": []})
    monkeypatch.setattr(cli.transport, "call", lambda *a: {})
    monkeypatch.setattr(cli.workspace, "origin_url", lambda root: "")
    monkeypatch.setattr(cli.adapters, "probe_server", lambda: "")
    monkeypatch.setattr(cli.adapters, "resolve", lambda agents: ([], []))
    monkeypatch.setattr(cli.docs, "write_all", lambda *a: [])
    monkeypatch.setattr(cli.doctor, "run", lambda *a, **kw: ([], {}))
    configured = []
    monkeypatch.setattr(mode, "configure", lambda selected, root: configured.append(selected))
    assert cli.cmd_install(args) == 0
    assert configured == [mode.HOSTED]


def test_legacy_explicit_mode_still_passes_key(tmp_path, monkeypatch):
    args = cli.build_parser().parse_args(["install", "cw_0123456789abcdef0123456789abcdef", "--mode", "sovereign"])
    monkeypatch.setattr(cli.workspace, "root_for", lambda start=None: tmp_path)
    seen = []
    monkeypatch.setattr(cli, "_install_sovereign", lambda args, root, key: seen.append(key) or 0)
    assert cli.cmd_install(args) == 0
    assert seen == ["cw_0123456789abcdef0123456789abcdef"]


def _first_use(tmp_path, monkeypatch):
    monkeypatch.delenv("NOVGRAPH_API_BASE", raising=False)
    monkeypatch.setattr(cli.credentials, "load", lambda: "")
    # Stop after authentication, before any real runtime or repository writes.
    def rejected(key, method, path):
        assert (method, path) == ("GET", "/v1/entitlements")
        raise transport.ApiError(401, "test account rejected")
    monkeypatch.setattr(cli.transport, "request", rejected)
    return cli.build_parser().parse_args(["install", "sovereign"])


def test_first_use_prompts_hidden_and_never_prints_key(tmp_path, monkeypatch, capsys):
    args = _first_use(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "  secret-value  ")
    stored = []
    monkeypatch.setattr(cli.credentials, "store", stored.append)
    assert cli._install_sovereign(args, tmp_path, "") == 2
    assert stored == ["secret-value"]
    output = capsys.readouterr()
    assert "secret-value" not in output.out + output.err


@pytest.mark.parametrize("failure", [EOFError, KeyboardInterrupt, cli.getpass.GetPassWarning])
def test_failed_hidden_prompt_does_not_store_or_contact_account(
        failure, tmp_path, monkeypatch):
    args = _first_use(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    def fail(prompt):
        if failure is cli.getpass.GetPassWarning:
            warnings.warn("no secure terminal", failure)
        raise failure()
    monkeypatch.setattr(cli.getpass, "getpass", fail)
    monkeypatch.setattr(cli.credentials, "store", lambda key: pytest.fail("stored credential"))
    monkeypatch.setattr(cli.transport, "request", lambda *a: pytest.fail("account contacted"))
    assert cli._install_sovereign(args, tmp_path, "") == 2


def test_noninteractive_first_use_has_actionable_setup(tmp_path, monkeypatch, capsys):
    args = _first_use(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: pytest.fail("prompted"))
    assert cli._install_sovereign(args, tmp_path, "") == 2
    assert "novgraph key -" in capsys.readouterr().err

import subprocess
from unittest.mock import Mock

import pytest

import bootstrap


@pytest.mark.parametrize("destination", ["implicit", "home", "install_dir", "redirected"])
@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("allow_install", [False, True])
def test_old_engine_repair_requires_a_managed_checkout_and_install_permission(
    monkeypatch, tmp_path, managed, allow_install, destination
):
    home = tmp_path / "home"
    agent = home / ".hermes" / "hermes-agent"
    agent.mkdir(parents=True)
    monkeypatch.setattr(bootstrap.Path, "home", lambda: home)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("HERMES_INSTALL_DIR", raising=False)
    monkeypatch.delenv("INSTALL_DIR", raising=False)
    if destination == "home":
        monkeypatch.setenv("HERMES_HOME", str(agent.parent))
    if destination == "install_dir":
        monkeypatch.setenv("HERMES_INSTALL_DIR", str(agent))
    if destination == "redirected":
        monkeypatch.setenv("HERMES_INSTALL_DIR", str(home / "other-agent"))
    replies = {
        ("remote", "get-url", "origin"): "https://github.com/RORHITD/amelias-agent.git",
        ("rev-parse", "--show-toplevel"): str(agent),
        ("status", "--porcelain", "--untracked-files=all"): "" if managed else " M run_agent.py",
    }
    monkeypatch.setattr(subprocess, "check_output", lambda args, **kwargs: replies[tuple(args[3:])])
    checker = Mock(side_effect=[bootstrap.EngineTooOld("too old"), None])
    installer = Mock()
    monkeypatch.setattr(bootstrap, "check_engine_is_tested", checker)
    monkeypatch.setattr(bootstrap, "install_hermes_agent", installer)

    if managed and allow_install and destination != "redirected":
        bootstrap.check_or_repair_engine(agent, allow_install=True)
        installer.assert_called_once_with()
        assert checker.call_count == 2
    else:
        with pytest.raises(bootstrap.EngineTooOld):
            bootstrap.check_or_repair_engine(agent, allow_install=allow_install)
        installer.assert_not_called()


def test_conversation_lock_prevents_recovery_until_the_owner_exits(monkeypatch, tmp_path):
    import server

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(sessions, target_is_directory=True)
    monkeypatch.setattr(server, "SESSION_DIR", alias)
    serve = Mock()
    monkeypatch.setattr(server, "_serve", serve)

    with server._lock_conversations(sessions):
        with pytest.raises(RuntimeError, match="Another server"):
            server.main()
        serve.assert_not_called()

    server.main()
    serve.assert_called_once_with()

def test_untested_engine_override_still_skips_repair(monkeypatch, tmp_path):
    agent = tmp_path / "agent"
    (agent / "hermes_cli").mkdir(parents=True)
    (agent / "hermes_cli" / "__init__.py").write_text('__version__ = "0.0.1"')
    monkeypatch.setenv(bootstrap.OVERRIDE_UNTESTED_ENGINE, "1")
    installer = Mock()
    monkeypatch.setattr(bootstrap, "install_hermes_agent", installer)

    bootstrap.check_or_repair_engine(agent, allow_install=True)
    installer.assert_not_called()


@pytest.mark.parametrize("stream_status, active_runs", [("ok", 0), ("ok", 1), ("degraded", 1)])
def test_desktop_health_names_its_folder_by_label_only(
    monkeypatch, tmp_path, stream_status, active_runs
):
    """The desktop app binds to revision AND conversation folder (review
    desktop4 r4 #2). The folder is reported only as the app's random label:
    aliases agree, other folders differ, and no path ever leaves the server."""
    from types import SimpleNamespace
    from urllib.parse import urlparse

    from api import routes

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(sessions, target_is_directory=True)
    other = tmp_path / "other"
    other.mkdir()
    (other / ".desktop-store-id").write_text("b" * 32)
    monkeypatch.setattr(routes, "_streams_lock_health", lambda: {"status": stream_status})
    monkeypatch.setattr(routes, "_run_lifecycle_health", lambda: {"active_runs": active_runs})
    monkeypatch.setattr(routes, "_accept_loop_health", lambda handler: {})
    monkeypatch.setattr(routes, "j", lambda handler, payload, **kw: (payload, kw.get("status", 200)))
    handler = SimpleNamespace(
        client_address=("127.0.0.1", 1234),
        headers={"Host": "127.0.0.1:8787", "X-Amelia-Desktop-Discovery": "1"},
    )

    def health(folder):
        monkeypatch.setattr(routes, "SESSION_DIR", folder)
        return routes._handle_health(handler, urlparse("/health"))

    monkeypatch.delenv("AMELIA_DESKTOP", raising=False)
    payload, status = health(sessions)
    assert "amelia_desktop" not in payload and "desktop_store" not in payload
    assert payload["active_runs"] == active_runs
    assert status == (200 if stream_status == "ok" else 503)

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setenv("AMELIA_DESKTOP_BUNDLE_REVISION", "f" * 40)
    assert health(sessions)[0]["desktop_store"] == ""  # no label yet: matches nothing
    (sessions / ".desktop-store-id").write_text("a" * 32 + "\n")
    payload, status = health(sessions)
    assert payload["desktop_store"] == "a" * 32
    assert payload["desktop_revision"] == "f" * 40
    assert status == (200 if stream_status == "ok" else 503)
    assert health(alias)[0]["desktop_store"] == "a" * 32
    assert health(other)[0]["desktop_store"] == "b" * 32
    (other / ".desktop-store-id").write_text("not a label")
    assert health(other)[0]["desktop_store"] == ""
    text = str(health(sessions)[0])
    assert str(tmp_path) not in text and "desktop_discovery_sessions" not in text

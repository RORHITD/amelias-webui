import os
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
    """server.main() takes the folder's lock before recovery or anything
    else, and exits 75 having called nothing when another holder has it."""
    import server
    from api import conversation_lock

    sessions = (tmp_path / "sessions").resolve()
    sessions.mkdir()
    monkeypatch.setattr(server, "SESSION_DIR", sessions)
    serve = Mock()
    monkeypatch.setattr(server, "_serve", serve)
    monkeypatch.setattr(conversation_lock, "watch", lambda held: None)
    real_hold = conversation_lock.hold
    monkeypatch.setattr(conversation_lock, "hold", lambda directory: real_hold(directory, wait=0.2))

    other = real_hold(sessions)
    try:
        with pytest.raises(SystemExit) as refused:
            server.main()
        assert refused.value.code == conversation_lock.IN_USE_EXIT
        serve.assert_not_called()
    finally:
        other.close()

    server.main()
    serve.assert_called_once()
    # Handover r6 (review r5 #2): main() never lets go of the folder once
    # _serve returns; the operating system does when the process ends. In
    # this process the test releases it so later tests start free.
    assert conversation_lock.held_here(), "the lock outlives _serve"
    conversation_lock._current.close()
    assert not conversation_lock.held_here()


def test_untested_engine_override_still_skips_repair(monkeypatch, tmp_path):
    agent = tmp_path / "agent"
    (agent / "hermes_cli").mkdir(parents=True)
    (agent / "hermes_cli" / "__init__.py").write_text('__version__ = "0.0.1"')
    monkeypatch.setenv(bootstrap.OVERRIDE_UNTESTED_ENGINE, "1")
    installer = Mock()
    monkeypatch.setattr(bootstrap, "install_hermes_agent", installer)

    bootstrap.check_or_repair_engine(agent, allow_install=True)
    installer.assert_not_called()


def _label_file(folder, label, made_for=None):
    from api.desktop_session import folder_identity

    identity = made_for or folder_identity(folder)
    (folder / ".desktop-store-id").write_bytes(f"{label}\n{identity}\n".encode())


@pytest.mark.parametrize("stream_status, active_runs", [("ok", 0), ("ok", 1), ("degraded", 1)])
def test_desktop_health_names_its_folder_by_label_only(
    monkeypatch, tmp_path, stream_status, active_runs
):
    """The desktop app binds to revision AND conversation folder (review
    desktop4 r4 #2). The folder is reported only as the app's random label,
    valid only in the folder it was made for: aliases agree, copies and other
    folders never do (review redesign r1 #3), and no path ever leaves the
    server, whatever the request looks like (review redesign r1 #11)."""
    from types import SimpleNamespace
    from urllib.parse import urlparse

    from api import routes

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(sessions, target_is_directory=True)
    monkeypatch.setattr(routes, "_streams_lock_health", lambda: {"status": stream_status})
    monkeypatch.setattr(routes, "_run_lifecycle_health", lambda: {"active_runs": active_runs})
    monkeypatch.setattr(routes, "_accept_loop_health", lambda handler: {})
    monkeypatch.setattr(routes, "j", lambda handler, payload, **kw: (payload, kw.get("status", 200)))

    def health(folder, **request):
        monkeypatch.setattr(routes, "SESSION_DIR", folder)
        h = SimpleNamespace(
            client_address=request.get("client", ("127.0.0.1", 1234)),
            headers={"Host": "127.0.0.1:8787", **request.get("headers", {})},
        )
        return routes._handle_health(h, urlparse("/health"))

    monkeypatch.delenv("AMELIA_DESKTOP", raising=False)
    payload, status = health(sessions)
    assert "amelia_desktop" not in payload and "desktop_store" not in payload
    assert payload["active_runs"] == active_runs
    assert status == (200 if stream_status == "ok" else 503)

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setenv("AMELIA_DESKTOP_BUNDLE_REVISION", "f" * 40)
    assert health(sessions)[0]["desktop_store"] == ""  # no label yet: matches nothing
    _label_file(sessions, "a" * 32)
    # Handover r4: only a process holding the folder's lock names it.
    assert health(sessions)[0]["desktop_store"] == "", "not held: no label"
    from api import conversation_lock

    held = conversation_lock.hold(sessions.resolve())
    request_close = held.close
    try:
        _health_checks_while_held(health, sessions, alias, tmp_path, stream_status)
    finally:
        request_close()
    assert health(sessions)[0]["desktop_store"] == "", "released: no label"


def _health_checks_while_held(health, sessions, alias, tmp_path, stream_status):
    import shutil

    payload, status = health(sessions)
    assert payload["desktop_store"] == "a" * 32
    assert payload["desktop_revision"] == "f" * 40
    assert status == (200 if stream_status == "ok" else 503)
    assert health(alias)[0]["desktop_store"] == "a" * 32, "another name for the folder"

    copy = tmp_path / "copy"
    shutil.copytree(sessions, copy)
    assert (copy / ".desktop-store-id").read_text() == (sessions / ".desktop-store-id").read_text()
    assert health(copy)[0]["desktop_store"] == "", "a copy never reports the original's label"

    other = tmp_path / "other"
    other.mkdir()
    _label_file(other, "b" * 32)
    assert health(other)[0]["desktop_store"] == "b" * 32
    (other / ".desktop-store-id").write_text("not a label")
    assert health(other)[0]["desktop_store"] == ""
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".desktop-store-id").symlink_to(sessions / ".desktop-store-id")
    assert health(linked)[0]["desktop_store"] == "", "a link is never a label"

    for request in (
        {},
        {"headers": {"X-Amelia-Desktop-Discovery": "1"}},
        {"headers": {"X-Amelia-Desktop-Discovery": "1", "Origin": "https://example.com"}},
        {"headers": {"X-Amelia-Desktop-Discovery": "1", "X-Forwarded-For": "203.0.113.9"}},
        {"headers": {"X-Amelia-Desktop-Discovery": "1", "Forwarded": "for=203.0.113.9"}},
        {"client": ("192.0.2.1", 1234), "headers": {"X-Amelia-Desktop-Discovery": "1"}},
    ):
        text = str(health(sessions, **request)[0])
        assert str(tmp_path) not in text and str(sessions.resolve()) not in text, request
        assert "desktop_discovery_sessions" not in text, request


def test_label_file_format_is_exact_and_matches_the_desktop_reader(tmp_path):
    """Review r2 #8: a valid label with a third line `café` was kept by the
    desktop app and refused by the server, so a healthy current server looked
    like an earlier version forever. Both readers now accept exactly
    `<32 lowercase hex>\\n<identity>\\n` in at most 256 ASCII bytes, and refuse
    everything else the same way (amelia_connector::store::parse_label)."""
    from api.desktop_session import desktop_store_label, folder_identity, parse_store_label

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    good = f"{'a' * 32}\n{folder_identity(sessions)}\n".encode()
    (sessions / ".desktop-store-id").write_bytes(good)
    assert desktop_store_label(sessions) == "a" * 32
    for damaged in (
        good + "café\n".encode(),
        good + b"extra\n",
        good.replace(b"\n", b"\r\n"),
        good[:-1],
        good + b" " * 300,
        good.upper(),
        b"a" * 32 + b"\n\n",
    ):
        (sessions / ".desktop-store-id").write_bytes(damaged)
        assert desktop_store_label(sessions) == "", damaged
    assert parse_store_label(good) == ("a" * 32, folder_identity(sessions))
    assert parse_store_label(b"a" * 32 + b"\nu:1 2\n") is None, "no spaces in an identity"


def test_windows_identity_is_volume_and_file_id_not_creation_time(monkeypatch, tmp_path):
    """Review r2 #4: on Windows the label was bound to the creation time
    alone, so a copy restored with its timestamps kept the original's label.
    The Windows identity is the volume serial and file ID; on a Windows
    machine both readers are compared by the desktop test
    store::tests::the_app_and_the_server_agree_on_a_folder_identity_and_label."""
    import inspect

    from api import desktop_session

    source = inspect.getsource(desktop_session.folder_identity)
    assert "birthtime" not in source and "ctime" not in source
    calls = []
    monkeypatch.setattr(desktop_session.os, "name", "nt")
    monkeypatch.setattr(desktop_session, "_windows_identity", lambda path: calls.append(path) or "w:1:2")
    assert desktop_session.folder_identity(tmp_path) == "w:1:2"
    assert calls == [os.path.realpath(tmp_path)]

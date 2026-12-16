"""One server per conversation folder, decided by the operating system
(desktop 0.2.7 handover, round 4).

These tests run real processes: real ``server.py`` servers and separate
Python processes taking the real lock. Every server listens on a free port
picked for the test, never 8787, and each test stops only the processes it
started, by their own handle.
"""

import hashlib
import os
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from api import conversation_lock

REPO = Path(__file__).resolve().parent.parent


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(base, port, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key in ("PATH", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "TMPDIR", "LANG", "PYTHONPATH")
    }
    state = base / "state"
    env.update({
        "HOME": str(base / "home"),
        "USERPROFILE": str(base / "home"),
        "LOCALAPPDATA": str(base / "home"),
        "HERMES_HOME": str(state),
        "HERMES_BASE_HOME": str(state),
        "HERMES_CONFIG_PATH": str(state / "config.yaml"),
        "HERMES_WEBUI_STATE_DIR": str(state),
        "HERMES_WEBUI_DEFAULT_WORKSPACE": str(base / "workspace"),
        "HERMES_WEBUI_HOST": "127.0.0.1",
        "HERMES_WEBUI_PORT": str(port),
        "HERMES_WEBUI_PASSWORD": "",
        "HERMES_WEBUI_TEST_NETWORK_BLOCK": "1",
        "AMELIA_DESKTOP": "1",
        "AMELIA_DESKTOP_BUNDLE_REVISION": "f" * 40,
    })
    env.update(extra)
    return env


def _start(base, port, log_name, **extra):
    (base / "home").mkdir(exist_ok=True)
    log = open(base / log_name, "wb")
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "server.py")],
        cwd=str(REPO),
        env=_env(base, port, **extra),
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    log.close()
    return proc


def _health(port, timeout=1.0):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            return r.status
    except Exception:
        return None


def _wait_healthy(proc, port, deadline=60):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if proc.poll() is not None:
            return False
        if _health(port):
            return True
        time.sleep(0.2)
    return False


def _listening(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _snapshot(folder):
    files = {}
    for path in sorted(Path(folder).rglob("*")):
        if path.is_file():
            st = path.stat()
            files[str(path.relative_to(folder))] = (
                st.st_size,
                st.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return files


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.fixture
def base(tmp_path):
    return tmp_path.resolve()


def test_second_server_cannot_start_or_write_while_the_first_holds_the_folder(base):
    import json

    first_port, second_port = _free_port(), _free_port()
    (base / "state").mkdir()
    (base / "state" / "settings.json").write_text(json.dumps({"default_workspace": str(base / "workspace")}))
    first = _start(base, first_port, "first.log")
    try:
        assert _wait_healthy(first, first_port), (base / "first.log").read_text(errors="replace")
        sessions = base / "state" / "sessions"
        assert (sessions / ".server.address").read_text().strip() == f"127.0.0.1:{first_port}"
        time.sleep(1.0)  # let the first server finish its own start-up writes
        # Review r4 #4: a losing server must not even import configuration,
        # which would save its own default workspace into settings.json.
        assert (base / "state" / "settings.json").exists()
        before = _snapshot(base / "state")

        second = _start(
            base, second_port, "second.log",
            HERMES_WEBUI_DEFAULT_WORKSPACE=str(base / "workspace-b"),
        )
        try:
            code = second.wait(timeout=60)
        finally:
            _stop(second)
        output = (base / "second.log").read_text(errors="replace")
        assert code == conversation_lock.IN_USE_EXIT, output
        assert "Another copy of Amelia is using these conversations" in output
        assert not _listening(second_port), "the second server never listened"
        assert _snapshot(base / "state") == before, "the second server wrote nothing"
        assert not (base / "workspace-b").exists(), "nor created its workspace"
        assert _health(first_port) == 200, "the first server is untouched"
    finally:
        _stop(first)


def test_the_folder_is_free_again_when_the_holder_exits(base):
    first_port, second_port = _free_port(), _free_port()
    first = _start(base, first_port, "first.log")
    try:
        assert _wait_healthy(first, first_port), (base / "first.log").read_text(errors="replace")
    finally:
        _stop(first)  # the person quits it; the operating system frees the lock
    second = _start(base, second_port, "second.log")
    try:
        assert _wait_healthy(second, second_port), (base / "second.log").read_text(errors="replace")
        sessions = base / "state" / "sessions"
        assert (sessions / ".server.address").read_text().strip() == f"127.0.0.1:{second_port}"
    finally:
        _stop(second)


_HOLDER = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, sys.argv[1])
    from api import conversation_lock
    from pathlib import Path
    folder = Path(sys.argv[2])
    try:
        held = conversation_lock.hold(folder, wait=float(sys.argv[3]))
    except conversation_lock.FolderInUse:
        sys.exit(conversation_lock.IN_USE_EXIT)
    (folder / ("written-by-" + sys.argv[4])).write_text("x")
    print("held", flush=True)
    time.sleep(float(sys.argv[5]))
""")


def _holder(folder, name, wait=0.0, linger=60.0):
    return subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(REPO), str(folder), str(wait), name, str(linger)],
        stdout=subprocess.PIPE,
        text=True,
    )


def test_two_processes_one_lock_on_this_os(base):
    folder = base / "sessions"
    folder.mkdir()
    first = _holder(folder, "first")
    try:
        assert first.stdout.readline().strip() == "held"
        second = _holder(folder, "second", wait=0.5)
        assert second.wait(timeout=30) == conversation_lock.IN_USE_EXIT
        assert not (folder / "written-by-second").exists()
    finally:
        _stop(first)
    third = _holder(folder, "third", linger=0)
    assert third.wait(timeout=30) == 0, "free once the holder exited"
    assert (folder / "written-by-third").exists()


def test_a_waiting_server_takes_the_folder_once_the_holder_exits(base):
    """A server restarting itself on Windows starts its replacement before
    the old process has exited; the replacement waits briefly instead of
    giving up."""
    folder = base / "sessions"
    folder.mkdir()
    first = _holder(folder, "first", linger=1.5)
    assert first.stdout.readline().strip() == "held"
    second = _holder(folder, "second", wait=20, linger=0)
    assert second.wait(timeout=30) == 0
    first.wait(timeout=30)
    assert (folder / "written-by-second").exists()


@pytest.mark.skipif(os.name == "nt", reason="creating links needs extra rights on Windows")
def test_sessions_link_is_resolved_once_and_a_swapped_link_is_never_followed(base):
    """Review r3 #2: a server whose `sessions` link was redirected wrote its
    conversations into another server's folder and reported that folder's
    label. The folder is now resolved once, at start, and the lock follows
    the real folder; a server whose path changes underneath it stops."""
    a, b = base / "A", base / "B"
    a.mkdir()
    b.mkdir()
    state = base / "state"
    state.mkdir()
    (state / "sessions").symlink_to(a, target_is_directory=True)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from api.config import SESSION_DIR, SESSION_INDEX_FILE; "
        "print(SESSION_DIR); print(SESSION_INDEX_FILE.parent)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(REPO)],
        env={**_env(base, _free_port())},
        capture_output=True, text=True, check=True,
    ).stdout.split()
    assert out == [str(a), str(a)], "every write goes to the real folder"

    held = conversation_lock.hold(a)
    try:
        assert held.still_ours() and conversation_lock.held_here()
        # Redirecting the link does not move what this server holds or writes.
        (state / "sessions").unlink()
        (state / "sessions").symlink_to(b, target_is_directory=True)
        assert held.still_ours()
        with pytest.raises(conversation_lock.FolderInUse):
            conversation_lock.hold(state / "sessions")  # not a real path: refused
        # A second server for B holds B, a different folder: both are fine.
        other = conversation_lock.hold(b)
        other.close()
        # Replacing the real folder itself is noticed.
        a.rename(base / "A-moved")
        a.mkdir()
        assert not held.still_ours()
    finally:
        held.close()


@pytest.mark.skipif(os.name == "nt", reason="Windows refuses to move a folder with an open file")
def test_a_server_whose_folder_was_replaced_stops(base):
    port = _free_port()
    server = _start(base, port, "server.log")
    try:
        assert _wait_healthy(server, port), (base / "server.log").read_text(errors="replace")
        sessions = base / "state" / "sessions"
        sessions.rename(base / "state" / "sessions-moved")
        sessions.mkdir()
        assert server.wait(timeout=15) == conversation_lock.IN_USE_EXIT
        assert "moved or replaced" in (base / "server.log").read_text(errors="replace")
    finally:
        _stop(server)


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_windows_refuses_to_move_a_held_folder(base):
    folder = base / "sessions"
    held = conversation_lock.hold(folder)
    try:
        with pytest.raises(OSError):
            folder.rename(base / "moved")
        assert held.still_ours()
    finally:
        held.close()


@pytest.mark.skipif(os.name == "nt", reason="creating links needs extra rights on Windows")
def test_a_second_server_reaching_the_folder_through_another_name_is_refused(base):
    """The original alias-versus-real-path contention case: the same folder
    named through a link is the same lock."""
    first_port, second_port = _free_port(), _free_port()
    first = _start(base, first_port, "first.log")
    try:
        assert _wait_healthy(first, first_port), (base / "first.log").read_text(errors="replace")
        alias = base / "state-alias"
        alias.symlink_to(base / "state", target_is_directory=True)
        time.sleep(1.0)
        before = _snapshot(base / "state")
        second = _start(base, second_port, "second.log", HERMES_WEBUI_STATE_DIR=str(alias))
        try:
            assert second.wait(timeout=60) == conversation_lock.IN_USE_EXIT
        finally:
            _stop(second)
        assert _snapshot(base / "state") == before
    finally:
        _stop(first)


def _post(port, path, body):
    import json

    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}


@pytest.mark.skipif(os.name == "nt", reason="Windows refuses to move a folder with an open file")
def test_a_server_never_writes_into_another_servers_folder_after_a_swap(base):
    """Review r4 #3: A's folder was moved aside and its old place linked to
    B's folder; a rename on A landed in B within milliseconds, before A's
    watchdog ran. Every file operation inside the folder now checks first."""
    import urllib.error  # noqa: F401  (used by _post)

    a_base, b_base = base / "a", base / "b"
    a_base.mkdir()
    b_base.mkdir()
    a_port, b_port = _free_port(), _free_port()
    a = _start(a_base, a_port, "a.log")
    b = _start(b_base, b_port, "b.log")
    try:
        assert _wait_healthy(a, a_port), (a_base / "a.log").read_text(errors="replace")
        assert _wait_healthy(b, b_port), (b_base / "b.log").read_text(errors="replace")
        status, created = _post(a_port, "/api/session/new", {})
        assert status == 200, created
        session_id = (created.get("session") or {}).get("session_id") or created.get("session_id")
        assert session_id
        time.sleep(1.0)
        b_sessions = b_base / "state" / "sessions"
        before = _snapshot(b_sessions)
        a_sessions = a_base / "state" / "sessions"
        a_sessions.rename(a_base / "state" / "sessions-moved")
        a_sessions.symlink_to(b_sessions, target_is_directory=True)
        status, _ = _post(a_port, "/api/session/rename", {"session_id": session_id, "title": "Moved"})
        assert status != 200, "the write was refused"
        assert _snapshot(b_sessions) == before, "nothing landed in B's folder"
        assert a.wait(timeout=15) == conversation_lock.IN_USE_EXIT
        assert _health(b_port) == 200, "B is untouched"
    finally:
        _stop(a)
        _stop(b)


_GUARDED = textwrap.dedent("""
    import os, sys
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from api import conversation_lock
    folder = Path(sys.argv[2])
    held = conversation_lock.hold(folder)
    conversation_lock.guard(held)
    (folder / "before.txt").write_text("ok")
    # Someone else moves the folder and puts a new one in its place.
    import subprocess
    subprocess.run([sys.executable, "-c", "import os, sys; os.rename(sys.argv[1], sys.argv[2]); os.mkdir(sys.argv[1])",
                    str(folder), str(folder.with_name("moved"))], check=True)
    results = []
    for attempt in (
        lambda: (folder / "after.txt").write_text("x"),
        lambda: open(folder / "before.txt").read(),
        lambda: os.replace(folder.with_name("moved") / "before.txt", folder / "x.txt"),
    ):
        try:
            attempt()
            results.append("allowed")
        except PermissionError:
            results.append("refused")
    print(",".join(results))
""")


@pytest.mark.skipif(os.name == "nt", reason="Windows refuses to move a folder with an open file")
def test_every_file_operation_in_a_replaced_folder_is_refused(base):
    folder = base / "sessions"
    out = subprocess.run(
        [sys.executable, "-c", _GUARDED, str(REPO), str(folder)],
        capture_output=True, text=True, timeout=60,
    )
    assert out.stdout.strip() == "refused,refused,refused", out.stderr
    assert not (folder / "after.txt").exists() and not (folder / "x.txt").exists()


def test_network_storage_is_refused_and_nothing_is_created(base, monkeypatch):
    """Review r4 #7: a lock on a network share may exclude only processes
    on one computer. Such storage is refused, distinctly from a folder in use,
    before anything is created there."""
    monkeypatch.setattr(conversation_lock, "storage_is_local", lambda path: False)
    folder = base / "share" / "sessions"
    with pytest.raises(conversation_lock.UnsupportedFolder) as refused:
        conversation_lock.hold(folder)
    assert refused.value.exit_code == conversation_lock.UNSUPPORTED_EXIT != conversation_lock.IN_USE_EXIT
    assert not folder.exists()


def test_the_local_disk_counts_as_local_storage(base):
    assert conversation_lock.storage_is_local(base)


def test_linux_network_mounts_are_recognised(base):
    mountinfo = base / "mountinfo"
    mountinfo.write_text(
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "40 22 0:44 / /home/me/shared rw,relatime shared:9 - nfs4 srv:/export rw,local_lock=flock\n"
        "41 22 0:45 / /mnt/smb\\040box rw - cifs //box/share rw\n"
    )
    kind = lambda path: conversation_lock._linux_fs_type(path, str(mountinfo))  # noqa: E731
    assert kind("/home/me/notes") == "ext4"
    assert kind("/home/me/shared/.hermes/webui/sessions") == "nfs4"
    assert kind("/mnt/smb box/x") == "cifs"
    assert "nfs4" in conversation_lock._NETWORK_TYPES and "cifs" in conversation_lock._NETWORK_TYPES
    assert "ext4" not in conversation_lock._NETWORK_TYPES


def test_the_server_refuses_network_storage_with_its_own_code(base):
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); from api import conversation_lock as c; "
        "c.storage_is_local = lambda path: False; c.hold_or_exit(c.session_dir())"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(REPO)], env=_env(base, _free_port()),
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == conversation_lock.UNSUPPORTED_EXIT, out.stdout + out.stderr
    assert "own disk" in out.stdout
    assert not (base / "state").exists(), "nothing created"

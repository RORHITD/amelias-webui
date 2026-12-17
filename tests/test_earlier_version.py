"""Desktop 0.2.7 brings the earlier version's conversations into its own
folder (api/earlier_version.py), reading the earlier folder and never writing
it. The rules are exercised one by one on fixture folders, then with two real
servers (the earlier side kept running throughout), and, opt-in, with the real
0.2.6 server (WebUI 63ed6438):

    AMELIA_LEGACY_WEBUI=<a 63ed6438 checkout> pytest tests/test_earlier_version.py -k real_0_2_6

Every server listens on a free port picked for the test, never 8787, and each
test stops only the processes it started, by their own handle. Fictional
data only.
"""

import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from api import earlier_version
from tests.test_conversation_lock import _env, _free_port, _health, _snapshot, _start, _stop, _wait_healthy

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def base(tmp_path):
    return tmp_path


def _conversation(sid, title, *messages, **extra):
    data = {
        "session_id": sid,
        "title": title,
        "messages": [{"role": "user" if i % 2 == 0 else "assistant", "content": m} for i, m in enumerate(messages)],
        "created_at": 1700000000.0 + len(sid),
        "updated_at": 1700000100.0 + len(sid),
    }
    data.update(extra)
    return json.dumps(data, indent=2).encode("utf-8")


def _earlier(base, conversations=(), files=None, tombstone=None):
    """A folder laid out as 0.2.6 left it."""
    earlier = base / "earlier"
    sessions = earlier / "sessions"
    sessions.mkdir(parents=True)
    for sid, data in conversations:
        (sessions / f"{sid}.json").write_bytes(data)
    (sessions / "_index.json").write_text("[]")
    (sessions / "_run_journal").mkdir()
    (sessions / "_run_journal" / "run-1.json").write_text("{}")
    (sessions / "_turn_journal").mkdir()
    (sessions / "_turn_journal" / "turn-1.json").write_text("{}")
    (sessions / "fictional0000.json.bak").write_text("{}")
    (sessions / ".desktop-store-id").write_text("x" * 32 + "\nu:1:2\n")
    if tombstone is not None:
        (sessions / "_deleted_webui_sessions.json").write_text(json.dumps({"version": 1, "ids": tombstone}))
    for name, text in (files or {}).items():
        path = earlier / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return earlier


def _state(base):
    return base / "state"


def _record(state):
    return json.loads((state / "sessions" / earlier_version.RECORD_FILE).read_text())["sessions"]


def _sessions(state):
    return {
        p.stem: json.loads(p.read_text(encoding="utf-8"))
        for p in (state / "sessions").glob("*.json")
        if not p.name.startswith("_") and not p.name.startswith(".")
    }


def test_first_start_copies_settings_keys_tombstone_and_every_conversation(base):
    earlier = _earlier(
        base,
        [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi", "hello")),
         ("bbbbbbbbbbbb", _conversation("bbbbbbbbbbbb", "Second", "q", "a"))],
        files={
            "settings.json": '{"show_cli_sessions": false, "default_workspace": "/Users/someone/work"}',
            "workspaces.json": "[]",
            "projects.json": "{}",
            "last_workspace.txt": "/Users/someone/work",
            ".pbkdf2_key": "k" * 32,
            ".signing_key": "s" * 32,
            ".sessions.json": "{}",
            "attachments/att-1/photo.png": "png",
            "uploads/up-1.txt": "upload",
        },
        tombstone=["deadbeefdead"],
    )
    os.chmod(earlier / ".signing_key", 0o600)
    state = _state(base)
    result = earlier_version.bring_over(state, earlier)
    assert result["first_start"] and result["copied"] == 2 and result["bookkeeping"] == 1
    assert result["files"] == 9, result
    assert set(_sessions(state)) == {"aaaaaaaaaaaa", "bbbbbbbbbbbb"}
    assert (state / "sessions" / "aaaaaaaaaaaa.json").read_bytes() == (earlier / "sessions" / "aaaaaaaaaaaa.json").read_bytes()
    assert json.loads((state / "settings.json").read_text())["show_cli_sessions"] is False
    assert (state / "attachments" / "att-1" / "photo.png").read_text() == "png"
    assert (state / "uploads" / "up-1.txt").read_text() == "upload"
    assert json.loads((state / "sessions" / "_deleted_webui_sessions.json").read_text())["ids"] == ["deadbeefdead"]
    if os.name != "nt":
        assert (state / ".signing_key").stat().st_mode & 0o777 == 0o600, "sign-in keys keep their mode"
    assert set(_record(state)) == {"aaaaaaaaaaaa", "bbbbbbbbbbbb"}
    assert result["index_reset"] and not (state / "sessions" / "_index.json").exists()


def test_nothing_in_the_earlier_folder_is_ever_changed(base):
    earlier = _earlier(
        base,
        [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi")),
         ("cccccccccccc", b"not json at all"),
         ("dddddddddddd", _conversation("eeeeeeeeeeee", "Wrong id inside", "x"))],
        files={"settings.json": "{}", "attachments/a/b.txt": "b", "bootstrap-8787.log": "log", "models_cache.json": "{}"},
    )
    state = _state(base)
    before = _snapshot(earlier)
    for _ in range(3):
        earlier_version.bring_over(state, earlier)
        # Every rule, including the ones that write here, reads only there.
        (state / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "Changed here", "hi", "yo"))
        (earlier / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "Changed there", "hi", "no"))
        before = _snapshot(earlier)
        earlier_version.bring_over(state, earlier)
        assert _snapshot(earlier) == before, "the earlier folder is read, never written"
    assert "cccccccccccc" not in _sessions(state) and "dddddddddddd" not in _sessions(state)
    assert "cccccccccccc" not in _record(state), "damage is looked at again next start"
    assert not (state / "bootstrap-8787.log").exists() and not (state / "models_cache.json").exists()


def test_an_unchanged_conversation_is_left_alone_so_a_deletion_sticks(base):
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))])
    state = _state(base)
    assert earlier_version.bring_over(state, earlier)["copied"] == 1
    (state / "sessions" / "aaaaaaaaaaaa.json").unlink()  # deleted in 0.2.7
    (state / "sessions" / "_index.json").write_text("[]")
    result = earlier_version.bring_over(state, earlier)
    assert result["copied"] == result["replaced"] == result["separate"] == 0
    assert not (state / "sessions" / "aaaaaaaaaaaa.json").exists(), "stays deleted"
    assert (state / "sessions" / "_index.json").exists() and not result["index_reset"]
    # Deleted in the earlier version after the copy: nothing is deleted here.
    earlier2 = _earlier(base / "two", [("bbbbbbbbbbbb", _conversation("bbbbbbbbbbbb", "Kept", "hi"))])
    state2 = _state(base / "two")
    earlier_version.bring_over(state2, earlier2)
    (earlier2 / "sessions" / "bbbbbbbbbbbb.json").unlink()
    earlier_version.bring_over(state2, earlier2)
    assert "bbbbbbbbbbbb" in _sessions(state2)


def test_a_conversation_changed_only_in_the_earlier_version_is_updated(base):
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))])
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    (state / "sessions" / "_index.json").write_text("[]")
    newer = _conversation("aaaaaaaaaaaa", "First", "hi", "hello", "more")
    (earlier / "sessions" / "aaaaaaaaaaaa.json").write_bytes(newer)
    result = earlier_version.bring_over(state, earlier)
    assert result["replaced"] == 1 and result["separate"] == 0 and result["index_reset"]
    assert (state / "sessions" / "aaaaaaaaaaaa.json").read_bytes() == newer
    assert _record(state)["aaaaaaaaaaaa"]["hash"] == hashlib.sha256(newer).hexdigest()
    assert set(_sessions(state)) == {"aaaaaaaaaaaa"}, "updated in place, not duplicated"


def test_a_conversation_changed_in_both_comes_in_as_a_separate_conversation(base):
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi", share_token="tok"))])
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    here = _conversation("aaaaaaaaaaaa", "First", "hi", "my reply here")
    (state / "sessions" / "aaaaaaaaaaaa.json").write_bytes(here)
    there = _conversation("aaaaaaaaaaaa", "First", "hi", "their reply there")
    (earlier / "sessions" / "aaaaaaaaaaaa.json").write_bytes(there)
    result = earlier_version.bring_over(state, earlier)
    assert result["separate"] == 1 and result["replaced"] == 0
    sessions = _sessions(state)
    assert (state / "sessions" / "aaaaaaaaaaaa.json").read_bytes() == here, "what 0.2.7 wrote is never replaced"
    others = [s for sid, s in sessions.items() if sid != "aaaaaaaaaaaa"]
    assert len(others) == 1
    copy = others[0]
    assert copy["title"] == "First (earlier version)"
    assert copy["messages"] == json.loads(there)["messages"]
    assert copy["session_id"] != "aaaaaaaaaaaa" and len(copy["session_id"]) == 12
    assert "share_token" not in copy, "a share names one conversation"
    # Once is enough: the same change is not brought in again.
    result = earlier_version.bring_over(state, earlier)
    assert result["separate"] == 0 and len(_sessions(state)) == 2


def test_a_conversation_deleted_in_0_2_7_then_changed_in_0_2_6_comes_back_separately(base):
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))])
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    (state / "sessions" / "aaaaaaaaaaaa.json").unlink()
    (earlier / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "First", "hi", "later"))
    result = earlier_version.bring_over(state, earlier)
    assert result["separate"] == 1
    assert not (state / "sessions" / "aaaaaaaaaaaa.json").exists()
    assert [s["title"] for s in _sessions(state).values()] == ["First (earlier version)"]


def test_damaged_logs_caches_journals_and_the_index_are_never_copied(base):
    earlier = _earlier(
        base,
        [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))],
        files={
            "bootstrap-8787.log": "log", "launchd-stdout.log": "log", "models_cache.json": "{}",
            "settings.json.tmp.1.2": "half", "sessions/.server.lock": "", "sessions/.server.address": "127.0.0.1:1\n",
            "workspace/project/file.txt": "the person's files", "sessions/_index.json": "[]",
        },
    )
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    names = sorted(p.relative_to(state).as_posix() for p in state.rglob("*") if p.is_file())
    assert names == ["sessions/_brought_over.json", "sessions/aaaaaaaaaaaa.json"], names
    assert not (state / "sessions" / ".desktop-store-id").exists(), "the label belongs to its own folder"


def test_new_attachments_come_over_later_and_existing_ones_are_never_overwritten(base):
    earlier = _earlier(base, files={"attachments/a/one.png": "one", "settings.json": '{"a": 1}'})
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    (state / "attachments" / "a" / "one.png").write_text("edited here")
    (state / "settings.json").write_text('{"a": 2}')
    (earlier / "attachments" / "a" / "one.png").write_text("edited there")
    (earlier / "attachments" / "b").mkdir()
    (earlier / "attachments" / "b" / "two.png").write_text("two")
    (earlier / "settings.json").write_text('{"a": 3}')
    (earlier / "new-top-level.json").write_text("{}")
    result = earlier_version.bring_over(state, earlier)
    assert result["files"] == 1
    assert (state / "attachments" / "a" / "one.png").read_text() == "edited here"
    assert (state / "attachments" / "b" / "two.png").read_text() == "two"
    assert (state / "settings.json").read_text() == '{"a": 2}', "settings were copied once"
    assert not (state / "new-top-level.json").exists(), "top-level files come over on the first start only"


def test_the_index_is_rebuilt_only_when_something_changed(base):
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))])
    state = _state(base)
    assert earlier_version.bring_over(state, earlier)["index_reset"]
    (state / "sessions" / "_index.json").write_text('[{"session_id": "aaaaaaaaaaaa"}]')
    assert not earlier_version.bring_over(state, earlier)["index_reset"]
    assert (state / "sessions" / "_index.json").exists()
    (earlier / "sessions" / "bbbbbbbbbbbb.json").write_bytes(_conversation("bbbbbbbbbbbb", "New there", "x"))
    assert earlier_version.bring_over(state, earlier)["index_reset"]
    assert not (state / "sessions" / "_index.json").exists()
    # Same folder, or no earlier folder: nothing happens at all.
    for same_or_missing in (state, base / "nowhere"):
        result = earlier_version.bring_over(state, same_or_missing)
        assert result["copied"] == result["files"] == 0 and not result["changed"]


def _get(port, path, host="127.0.0.1"):
    url = f"http://{host}:{port}{path}" if ":" not in host else f"http://[{host}]:{port}{path}"
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, json.loads(r.read() or b"{}")


def _post(port, path, body, host="127.0.0.1"):
    url = f"http://{host}:{port}{path}" if ":" not in host else f"http://[{host}]:{port}{path}"
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def _listed(port, host="127.0.0.1"):
    status, body = _get(port, "/api/sessions", host)
    assert status == 200
    rows = body.get("sessions") if isinstance(body, dict) else body
    return {row["session_id"]: row for row in rows if isinstance(row, dict) and row.get("session_id")}


def test_the_server_brings_things_over_under_its_lock_before_it_listens(base):
    """Two real servers. The earlier side (the shipped server on its own
    folder, standing in for 0.2.6) runs the whole time; the new one is told
    where the earlier folder is and starts beside it. The earlier folder is
    byte-identical throughout, and the earlier server keeps answering."""
    old_port, new_port = _free_port(), _free_port()
    old_state, new_state = base / "old", base / "new"
    (old_state / "sessions").mkdir(parents=True)
    (old_state / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "Fictional first", "hi", "hello"))
    (old_state / "sessions" / "fictional0000.json").write_bytes(
        b'{"session_id":"fictional0000","title":"Fictional","messages":[{"role":"user","content":"Fictional question"}],'
        b'"pending_user_message":"Fictional question","active_stream_id":"stream-1"}'
    )
    (old_state / "settings.json").write_text(json.dumps({"default_workspace": str(base / "workspace")}))
    earlier = _start(base, old_port, "old.log", HERMES_WEBUI_STATE_DIR=str(old_state))
    try:
        assert _wait_healthy(earlier, old_port), (base / "old.log").read_text(errors="replace")
        time.sleep(1.0)
        before = _snapshot(old_state)
        new = _start(base, new_port, "new.log", HERMES_WEBUI_STATE_DIR=str(new_state), AMELIA_EARLIER_STATE_DIR=str(old_state))
        try:
            assert _wait_healthy(new, new_port), (base / "new.log").read_text(errors="replace")
            log = (base / "new.log").read_text(errors="replace")
            assert "Brought over from the earlier version: 2 conversations copied" in log, log
            assert log.index("Brought over") < log.index("listening on"), "before it listens"
            assert set(_record(new_state)) == {"aaaaaaaaaaaa", "fictional0000"}
            listed = _listed(new_port)
            assert set(listed) == {"aaaaaaaaaaaa", "fictional0000"}, "exactly the conversations, no bookkeeping rows"
            assert listed["aaaaaaaaaaaa"]["title"] == "Fictional first"
            # The person opens the copy of the reply in progress: whatever
            # 0.2.7 writes, it writes in its own folder.
            status, _ = _get(new_port, "/api/session?session_id=fictional0000")
            assert status == 200
            status, _ = _post(new_port, "/api/session/rename", {"session_id": "aaaaaaaaaaaa", "title": "Renamed here"})
            assert status == 200
            time.sleep(0.5)
            assert _snapshot(old_state) == before, "the earlier folder is untouched"
            assert _health(old_port) == 200, "the earlier server is untouched"
            assert new_state.exists() and not (new_state / "sessions" / ".server.lock").samefile(old_state / "sessions" / ".server.lock")
        finally:
            _stop(new)
        # The earlier version keeps going: a conversation saved there (as
        # 0.2.6 saves one, atomically, once it has messages) and a change to
        # one the person already renamed here.
        made = "cccccccccccc"
        (old_state / "sessions" / f"{made}.json").write_bytes(_conversation(made, "Made there later", "q", "a"))
        status, _ = _post(old_port, "/api/session/rename", {"session_id": "aaaaaaaaaaaa", "title": "Renamed there"})
        assert status == 200
        time.sleep(0.5)
        before = _snapshot(old_state)
        new = _start(base, new_port, "new2.log", HERMES_WEBUI_STATE_DIR=str(new_state), AMELIA_EARLIER_STATE_DIR=str(old_state))
        try:
            assert _wait_healthy(new, new_port), (base / "new2.log").read_text(errors="replace")
            listed = _listed(new_port)
            titles = sorted(row["title"] for row in listed.values())
            assert "Renamed here" in titles, titles
            assert "Renamed there (earlier version)" in titles, titles
            assert made in listed, "the new conversation from the earlier version came over"
            assert _snapshot(old_state) == before
            assert _health(old_port) == 200
        finally:
            _stop(new)
    finally:
        _stop(earlier)


def test_without_desktop_mode_or_the_variable_nothing_is_brought_over(base):
    old_state = base / "old"
    (old_state / "sessions").mkdir(parents=True)
    (old_state / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "Fictional", "hi"))
    for extra in (
        {"AMELIA_DESKTOP": "", "AMELIA_EARLIER_STATE_DIR": str(old_state)},
        {},
    ):
        port = _free_port()
        new_state = base / f"new-{port}"
        server = _start(base, port, f"server-{port}.log", HERMES_WEBUI_STATE_DIR=str(new_state), **extra)
        try:
            assert _wait_healthy(server, port), (base / f"server-{port}.log").read_text(errors="replace")
            assert not (new_state / "sessions" / "aaaaaaaaaaaa.json").exists()
            assert not (new_state / "sessions" / earlier_version.RECORD_FILE).exists()
        finally:
            _stop(server)


@pytest.mark.skipif(not os.environ.get("AMELIA_LEGACY_WEBUI"), reason="needs a 0.2.6 WebUI checkout (63ed6438) in AMELIA_LEGACY_WEBUI")
def test_real_0_2_6_keeps_its_reply_in_progress_while_0_2_7_starts_beside_it(base):
    """The real server from desktop 0.2.6 (WebUI 63ed6438), on [::1] (where
    round 4's address check missed it), with a fictional reply in progress and
    a finished conversation. 0.2.7 starts beside it in its own folder: every
    byte of 0.2.6's folder is untouched throughout, 0.2.6 keeps answering,
    and what 0.2.6 writes later comes over on the next start."""
    legacy = Path(os.environ["AMELIA_LEGACY_WEBUI"])
    assert (legacy / "server.py").is_file()
    try:
        socket.socket(socket.AF_INET6).close()
    except OSError:
        pytest.skip("no IPv6 here")
    old_port, new_port = _free_port(), _free_port()
    old_state, new_state = base / "old", base / "new"
    (old_state / "sessions").mkdir(parents=True)
    turn = old_state / "sessions" / "fictional0000.json"
    turn_bytes = (
        b'{"session_id":"fictional0000","title":"Fictional","messages":[{"role":"user","content":"Fictional question"}],'
        b'"pending_user_message":"Fictional question","active_stream_id":"stream-1"}'
    )
    turn.write_bytes(turn_bytes)
    finished = old_state / "sessions" / "aaaaaaaaaaaa.json"
    finished.write_bytes(_conversation("aaaaaaaaaaaa", "Fictional finished", "hi", "hello"))
    (old_state / "settings.json").write_text(json.dumps({"default_workspace": str(base / "workspace")}))
    (base / "home").mkdir(exist_ok=True)
    env = _env(base, old_port, HERMES_WEBUI_STATE_DIR=str(old_state), HERMES_WEBUI_HOST="::1")
    env.pop("AMELIA_DESKTOP", None)
    env.pop("AMELIA_DESKTOP_BUNDLE_REVISION", None)
    log = open(base / "legacy.log", "wb")
    legacy_server = subprocess.Popen(
        [sys.executable, str(legacy / "server.py")], cwd=str(legacy), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    log.close()

    def legacy_health():
        try:
            with urllib.request.urlopen(f"http://[::1]:{old_port}/health", timeout=2) as r:
                return r.status
        except Exception:
            return None

    try:
        end = time.monotonic() + 120
        while legacy_health() != 200:
            assert legacy_server.poll() is None, (base / "legacy.log").read_text(errors="replace")
            assert time.monotonic() < end, "the 0.2.6 server did not answer"
            time.sleep(0.25)
        time.sleep(1.0)
        before = _snapshot(old_state)
        assert turn.read_bytes() == turn_bytes

        new = _start(base, new_port, "new.log", HERMES_WEBUI_STATE_DIR=str(new_state), AMELIA_EARLIER_STATE_DIR=str(old_state))
        try:
            assert _wait_healthy(new, new_port), (base / "new.log").read_text(errors="replace")
            listed = _listed(new_port)
            assert {"fictional0000", "aaaaaaaaaaaa"} <= set(listed)
            # The person opens the copy of the reply in progress in 0.2.7.
            status, _ = _get(new_port, "/api/session?session_id=fictional0000")
            assert status == 200
            time.sleep(0.5)
            assert turn.read_bytes() == turn_bytes, "0.2.6's reply in progress is untouched"
            assert _snapshot(old_state) == before, "0.2.6's folder is untouched"
            assert legacy_health() == 200 and legacy_server.poll() is None, "0.2.6 keeps running"
        finally:
            _stop(new)
        # 0.2.6 finishes: the finished conversation changes only there; the
        # one the person opened here changes there too.
        status, _ = _post(old_port, "/api/session/rename", {"session_id": "aaaaaaaaaaaa", "title": "Finished, renamed by 0.2.6"}, host="::1")
        assert status == 200
        status, _ = _post(old_port, "/api/session/rename", {"session_id": "fictional0000", "title": "Fictional, renamed by 0.2.6"}, host="::1")
        assert status == 200
        time.sleep(0.5)
        before = _snapshot(old_state)
        opened_here_changed = hashlib.sha256((new_state / "sessions" / "fictional0000.json").read_bytes()).hexdigest() != _record(new_state)["fictional0000"]
        new = _start(base, new_port, "new2.log", HERMES_WEBUI_STATE_DIR=str(new_state), AMELIA_EARLIER_STATE_DIR=str(old_state))
        try:
            assert _wait_healthy(new, new_port), (base / "new2.log").read_text(errors="replace")
            listed = _listed(new_port)
            assert listed["aaaaaaaaaaaa"]["title"] == "Finished, renamed by 0.2.6", "changed only there: updated here"
            titles = sorted(row["title"] for row in listed.values())
            if opened_here_changed:
                assert "Fictional, renamed by 0.2.6 (earlier version)" in titles, titles
            else:
                assert listed["fictional0000"]["title"] == "Fictional, renamed by 0.2.6", titles
            assert _snapshot(old_state) == before
            assert legacy_health() == 200
        finally:
            _stop(new)
    finally:
        _stop(legacy_server)


def _modes(root):
    out = {}
    for p in sorted(Path(root).rglob("*")):
        out[str(p.relative_to(root))] = oct(stat.S_IMODE(p.lstat().st_mode))
    return out


@pytest.mark.skipif(os.name == "nt", reason="mode bits are a Unix thing; Windows uses the profile's ACL")
def test_everything_brought_over_is_private_to_the_person(base):
    """Review r6 #1: 0.2.6 kept all of this inside the engine's 0700 home;
    the new folder and every file in it must be just as private, from the
    moment they exist, settings and sign-in keys included."""
    earlier = _earlier(
        base,
        [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))],
        files={"settings.json": '{"show_cli_sessions": false}', ".signing_key": "s" * 32,
               "attachments/a/scan.png": "png", "uploads/u.txt": "u"},
        tombstone=["deadbeefdead"],
    )
    for name in ("settings.json", ".signing_key", "attachments/a/scan.png"):
        os.chmod(earlier / name, 0o644)
    os.chmod(earlier / "attachments", 0o755)
    old_umask = os.umask(0o022)
    try:
        state = _state(base)
        earlier_version.bring_over(state, earlier)
    finally:
        os.umask(old_umask)
    modes = _modes(state)
    for path, mode in modes.items():
        expected = "0o700" if (state / path).is_dir() else "0o600"
        assert mode == expected, (path, mode)
    assert "settings.json" in modes and ".signing_key" in modes and "attachments/a/scan.png" in modes
    assert modes["sessions/_brought_over.json"] == "0o600"
    # An existing, too-open folder is tightened on the next start.
    os.chmod(state / "sessions", 0o755)
    os.chmod(state, 0o755)
    earlier_version.bring_over(state, earlier)
    assert oct(stat.S_IMODE((state / "sessions").stat().st_mode)) == "0o700"
    # A real server start keeps it that way, including the lock and address.
    port = _free_port()
    server = _start(base, port, "server.log", HERMES_WEBUI_STATE_DIR=str(state), AMELIA_EARLIER_STATE_DIR=str(earlier))
    try:
        assert _wait_healthy(server, port), (base / "server.log").read_text(errors="replace")
        for name in (".server.lock", ".server.address"):
            assert oct(stat.S_IMODE((state / "sessions" / name).stat().st_mode)) == "0o600", name
        # Everything the server itself writes (settings, the index, a new
        # conversation) is private too.
        status, created = _post(port, "/api/session/new", {})
        assert status == 200
        status, _ = _post(port, "/api/session/rename", {"session_id": "aaaaaaaaaaaa", "title": "Renamed"})
        assert status == 200
        time.sleep(0.5)
    finally:
        _stop(server)
    for path, mode in _modes(state).items():
        expected = "0o700" if (state / path).is_dir() else "0o600"
        assert mode == expected, (path, mode)
    assert "settings.json" in _modes(state) and "sessions/_index.json" in _modes(state)


def test_a_file_that_cannot_be_made_private_is_not_left_behind(base, monkeypatch):
    earlier = _earlier(base, files={".signing_key": "s" * 32})
    state = _state(base)
    real_chmod = os.chmod

    def failing_chmod(path, mode, *args, **kwargs):
        if str(path).endswith(".tmp"):
            raise PermissionError("no chmod here")
        return real_chmod(path, mode, *args, **kwargs)

    if os.name == "nt":
        pytest.skip("mode bits are a Unix thing")
    monkeypatch.setattr(os, "chmod", failing_chmod)
    result = earlier_version.bring_over(state, earlier)
    assert result["files"] == 0
    assert not (state / ".signing_key").exists()
    assert not list(state.glob(".*.tmp")), "no temporary file with the secret left behind"


def test_the_persons_own_files_come_over_whatever_they_are_called(base):
    """Review r6 #2: the engine-scratch rule (logs, backups, temporary
    files, caches) applied inside attachments and uploads, so a build log
    or a crash log someone attached never arrived."""
    names = ["build.log", "config.bak", "page.tmpl", "photo.png", "models_cache.json", "notes.tmp", "_index.json", ".hidden"]
    files = {f"attachments/aaaaaaaaaaaa/{n}": n for n in names}
    files["uploads/crash.log"] = "crash"
    files["bootstrap-8787.log"] = "engine log"
    earlier = _earlier(base, files=files)
    state = _state(base)
    result = earlier_version.bring_over(state, earlier)
    for n in names:
        assert (state / "attachments" / "aaaaaaaaaaaa" / n).read_text() == n, n
    assert (state / "uploads" / "crash.log").read_text() == "crash"
    assert not (state / "bootstrap-8787.log").exists(), "the engine's own top-level log is not a person's file"
    assert result["files"] == len(names) + 1


def test_a_file_caught_while_the_earlier_version_wrote_it_is_repaired_next_start(base):
    """Review r6 #2: 0.2.6 writes uploads in place. A partial file taken on
    one start is finished there later; the next start copies it again while
    the copy here is still what was brought over."""
    earlier = _earlier(base, files={"uploads/big.bin": "x" * 14})
    partial = earlier / "uploads" / "big.bin"
    os.utime(partial, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    assert (state / "uploads" / "big.bin").read_bytes() == b"x" * 14
    # 0.2.6 finishes writing (size and time change).
    partial.write_bytes(b"x" * 100_004)
    os.utime(partial, ns=(1_700_000_001_000_000_000, 1_700_000_001_000_000_000))
    result = earlier_version.bring_over(state, earlier)
    assert result["files"] == 1
    assert (state / "uploads" / "big.bin").read_bytes() == b"x" * 100_004, "repaired"
    # A file the person changed here is never overwritten, even when it
    # changes there too.
    (state / "uploads" / "big.bin").write_bytes(b"mine")
    partial.write_bytes(b"theirs" * 10)
    os.utime(partial, ns=(1_700_000_002_000_000_000, 1_700_000_002_000_000_000))
    earlier_version.bring_over(state, earlier)
    assert (state / "uploads" / "big.bin").read_bytes() == b"mine"
    # A file still changing while it is read is left for the next start.
    import api.earlier_version as module
    moving = earlier / "uploads" / "moving.bin"
    moving.write_bytes(b"a" * 10)
    real_read = module._read_stable

    def read_then_grow(source):
        if source.name == "moving.bin":
            before = os.stat(source)
            data = source.read_bytes()
            source.write_bytes(b"a" * 20)
            after = os.stat(source)
            return None if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(data) != after.st_size else (data, [after.st_size, after.st_mtime_ns])
        return real_read(source)

    module._read_stable = read_then_grow
    try:
        result = earlier_version.bring_over(state, earlier)
    finally:
        module._read_stable = real_read
    assert result["unstable"] >= 1 and not (state / "uploads" / "moving.bin").exists()
    result = earlier_version.bring_over(state, earlier)
    assert (state / "uploads" / "moving.bin").read_bytes() == b"a" * 20


def test_the_one_separate_copy_is_updated_not_multiplied(base):
    """Review r6 follow-up: three restarts after three changes in 0.2.6 made
    three "(earlier version)" copies. The one copy is updated while it is
    untouched here; only a copy the person changed here is left alone and a
    new one made."""
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))])
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    (state / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "First", "hi", "mine"))
    for n in range(3):
        (earlier / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "First", "hi", f"theirs {n}"))
        result = earlier_version.bring_over(state, earlier)
        assert result["separate"] == 1
    sessions = _sessions(state)
    assert len(sessions) == 2, sorted(s["title"] for s in sessions.values())
    fork = next(s for sid, s in sessions.items() if sid != "aaaaaaaaaaaa")
    assert fork["title"] == "First (earlier version)"
    assert fork["messages"][-1]["content"] == "theirs 2"
    record = json.loads((state / "sessions" / earlier_version.RECORD_FILE).read_text())["sessions"]["aaaaaaaaaaaa"]
    assert record["fork"] == fork["session_id"]
    # The person edits the separate copy here: it is kept, a new one is made.
    (state / "sessions" / f"{fork['session_id']}.json").write_bytes(_conversation(fork["session_id"], "First (earlier version)", "hi", "edited here"))
    (earlier / "sessions" / "aaaaaaaaaaaa.json").write_bytes(_conversation("aaaaaaaaaaaa", "First", "hi", "theirs 3"))
    earlier_version.bring_over(state, earlier)
    sessions = _sessions(state)
    assert len(sessions) == 3
    assert sessions[fork["session_id"]]["messages"][-1]["content"] == "edited here"


def test_a_damaged_record_brings_nothing_back(base, capsys):
    """Review r6 follow-up: with an unreadable record a conversation deleted
    here came back and 0.2.6's later edits were marked as seen. Now nothing
    is copied or replaced until the record can be read, and the log says so."""
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi")),
                              ("bbbbbbbbbbbb", _conversation("bbbbbbbbbbbb", "Second", "q"))],
                       files={"attachments/a/one.png": "one"})
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    (state / "sessions" / "aaaaaaaaaaaa.json").unlink()  # deleted here
    record = state / "sessions" / earlier_version.RECORD_FILE
    good = record.read_bytes()
    record.write_bytes(b"{not json")
    (earlier / "sessions" / "bbbbbbbbbbbb.json").write_bytes(_conversation("bbbbbbbbbbbb", "Second", "q", "later"))
    (earlier / "attachments" / "a" / "two.png").write_text("two")
    result = earlier_version.bring_over(state, earlier)
    assert result["record_unreadable"]
    assert "cannot be read" in capsys.readouterr().err
    assert not (state / "sessions" / "aaaaaaaaaaaa.json").exists(), "stays deleted"
    assert result["copied"] == result["replaced"] == result["separate"] == 0
    assert record.read_bytes() == b"{not json", "the damaged record is not rewritten"
    assert (state / "attachments" / "a" / "two.png").read_text() == "two", "files still come over"
    # Once the record is readable again, 0.2.6's later edit is not lost.
    record.write_bytes(good)
    result = earlier_version.bring_over(state, earlier)
    assert result["replaced"] == 1
    assert _sessions(state)["bbbbbbbbbbbb"]["messages"][-1]["content"] == "later"


def test_deleting_a_brought_over_conversation_removes_its_engine_rows_too(base):
    """Review r7 #2: the agent's session search reads the engine's state.db,
    so a conversation the person deleted must leave it (as in 0.2.6), brought
    over or not. The earlier version's own conversation file is never
    written; it still has its copy."""
    import sqlite3

    engine_home = base / "state"
    engine_home.mkdir(parents=True)
    db = engine_home / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("create table sessions (id text primary key, parent_session_id text, source text, model_config text, end_reason text, started_at real, ended_at real)")
        conn.execute("create table messages (id integer primary key, session_id text, role text, content text)")
        for sid in ("aaaaaaaaaaaa", "cccccccccccc"):
            conn.execute("insert into sessions (id, source) values (?, 'webui')", (sid,))
            conn.execute("insert into messages (session_id, role, content) values (?, 'user', 'fictional secret')", (sid,))
    old_state, new_state = base / "old", base / "new"
    (old_state / "sessions").mkdir(parents=True)
    original = _conversation("aaaaaaaaaaaa", "Fictional", "hi", "hello")
    (old_state / "sessions" / "aaaaaaaaaaaa.json").write_bytes(original)
    port = _free_port()
    server = _start(base, port, "server.log", HERMES_WEBUI_STATE_DIR=str(new_state), AMELIA_EARLIER_STATE_DIR=str(old_state))
    try:
        assert _wait_healthy(server, port), (base / "server.log").read_text(errors="replace")
        for sid in ("aaaaaaaaaaaa",):
            status, reply = _post(port, "/api/session/delete", {"session_id": sid})
            assert status == 200 and not reply.get("state_db_cleanup_failed"), reply
        assert not (new_state / "sessions" / "aaaaaaaaaaaa.json").exists()
        with sqlite3.connect(db) as conn:
            ids = {row[0] for row in conn.execute("select id from sessions")}
            texts = {row[0] for row in conn.execute("select content from messages where session_id = 'aaaaaaaaaaaa'")}
        assert "aaaaaaaaaaaa" not in ids and not texts, "nothing left for the agent's search"
        assert "cccccccccccc" in ids, "other conversations untouched"
        assert (old_state / "sessions" / "aaaaaaaaaaaa.json").read_bytes() == original, "the earlier version's file is never written"
    finally:
        _stop(server)


def test_the_persons_project_files_keep_their_normal_mode(base):
    """Review r7 #1: a process-wide umask made every file the agent or the
    in-app terminal created private (0600/0700), breaking Docker COPY, local
    web servers and shared repositories. The server's own state files are
    0600 by their own modes; a file written into the person's workspace by
    the server keeps the normal mode."""
    if os.name == "nt":
        pytest.skip("mode bits are a Unix thing")
    old_umask = os.umask(0o022)
    try:
        port = _free_port()
        state = base / "state"
        workspace = base / "workspace"
        workspace.mkdir()
        (state).mkdir()
        (state / "settings.json").write_text(json.dumps({"default_workspace": str(workspace)}))
        server = _start(base, port, "server.log", HERMES_WEBUI_STATE_DIR=str(state))
        try:
            assert _wait_healthy(server, port), (base / "server.log").read_text(errors="replace")
            status, created = _post(port, "/api/session/new", {})
            assert status == 200, created
            sid = (created.get("session") or {}).get("session_id") or created.get("session_id")
            status, reply = _post(port, "/api/file/create", {"session_id": sid, "path": "index.html", "content": "<p>fictional</p>"})
            assert status == 200, reply
            status, _ = _post(port, "/api/session/rename", {"session_id": sid, "title": "Renamed"})
            assert status == 200
            time.sleep(0.5)
        finally:
            _stop(server)
        assert oct(stat.S_IMODE((workspace / "index.html").stat().st_mode)) == "0o644", "the person's file keeps the normal mode"
        for name in ("settings.json", "sessions/_index.json", f"sessions/{sid}.json"):
            path = state / name
            if path.exists():
                assert oct(stat.S_IMODE(path.stat().st_mode)) == "0o600", name
        assert (state / f"sessions/{sid}.json").exists()
        assert "os.umask" not in (REPO / "server.py").read_text(encoding="utf-8"), "no process-wide umask"
    finally:
        os.umask(old_umask)


def test_a_deleted_attachment_stays_deleted(base):
    """Review r7 follow-up: a file brought over once and deleted here came
    back on the next start. Like conversations, it stays deleted."""
    earlier = _earlier(base, files={"attachments/a/one.png": "one", "attachments/a/two.png": "two"})
    state = _state(base)
    earlier_version.bring_over(state, earlier)
    (state / "attachments" / "a" / "one.png").unlink()
    result = earlier_version.bring_over(state, earlier)
    assert result["files"] == 0
    assert not (state / "attachments" / "a" / "one.png").exists(), "stays deleted"
    assert (state / "attachments" / "a" / "two.png").exists()
    # Even when the earlier version changes the deleted file later.
    (earlier / "attachments" / "a" / "one.png").write_text("one again")
    os.utime(earlier / "attachments" / "a" / "one.png", ns=(1_700_000_009_000_000_000, 1_700_000_009_000_000_000))
    earlier_version.bring_over(state, earlier)
    assert not (state / "attachments" / "a" / "one.png").exists()


def test_an_earlier_folder_that_does_not_answer_or_a_long_copy_never_stops_the_start(base, monkeypatch):
    """Review r7 follow-up: the copy had no time limit, so an unmounted or
    hung earlier folder kept our server from ever listening. A folder that
    does not answer is skipped for this start; a copy that runs too long
    stops and goes on at the next start."""
    earlier = _earlier(base, [(f"{i:012x}", _conversation(f"{i:012x}", f"C{i}", "hi")) for i in range(6)])
    state = _state(base)
    # Does not answer: skipped, logged, nothing created but the folder.
    import api.earlier_version as module
    monkeypatch.setattr(module, "_reachable", lambda folder, seconds=None: False)
    result = earlier_version.bring_over(state, earlier)
    assert result["unreachable"] and result["copied"] == 0
    monkeypatch.undo()
    # Out of time: the clock runs out after the first conversation.
    clock = [1000.0]

    def ticking():
        clock[0] += 50.0
        return clock[0]

    monkeypatch.setattr(module.time, "monotonic", ticking)
    result = earlier_version.bring_over(state, earlier, seconds=60.0)
    assert result["out_of_time"] and 0 < result["copied"] < 6
    monkeypatch.undo()
    result = earlier_version.bring_over(state, earlier)
    assert not result["out_of_time"] and len(_sessions(state)) == 6, "the rest at the next start"


def test_a_disk_without_mode_bits_is_noted_not_fatal(base, monkeypatch, capsys):
    """Review r7 follow-up: a chmod that does not stick (FAT, exFAT, NTFS on
    a Mac) crashed the server on every start. It is noted once; the copy and
    the start go on."""
    if os.name == "nt":
        pytest.skip("mode bits are a Unix thing")
    import api.earlier_version as module
    monkeypatch.setattr(module, "_modes_apply", None)
    monkeypatch.setattr(module, "_mode_note_printed", False)
    monkeypatch.setattr(os, "chmod", lambda path, mode, *a, **k: None)  # ignored, like FAT
    monkeypatch.setattr(module.stat, "S_IMODE", lambda mode: 0o777)  # and every mode reads back wide open
    earlier = _earlier(base, [("aaaaaaaaaaaa", _conversation("aaaaaaaaaaaa", "First", "hi"))], files={".signing_key": "s" * 32})
    state = _state(base)
    old_umask = os.umask(0o022)
    try:
        result = earlier_version.bring_over(state, earlier)
    finally:
        os.umask(old_umask)
    assert result["copied"] == 1 and result["files"] == 1
    assert "keeps no file permissions" in capsys.readouterr().err
    earlier_version.tighten_state_folder(state)  # also quiet, also harmless
    from api import conversation_lock
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    held = conversation_lock.hold(state / "sessions")
    held.close()

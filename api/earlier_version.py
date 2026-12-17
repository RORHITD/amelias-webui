"""Bring an earlier version's conversations into Amelia's own folder.

Desktop 0.2.7 writes only its own state folder (``HERMES_WEBUI_STATE_DIR``,
handed to it by the app). Desktop 0.2.6 wrote ``~/.hermes/webui`` and took no
lock, so a 0.2.6 server may still be running and writing there until the
computer restarts. The two must never write one file, so nothing here ever
writes, renames or removes anything in the earlier folder: it is only read.

``bring_over(state, earlier)`` runs once per server start, right after the
server has taken the lock on its own folder and before it imports anything
that writes, so the one server is the only writer of the new folder.

Everything written here is private to the person: every folder 0700 and
every file 0600 from the moment it exists (the earlier version kept all of
this inside the engine's 0700 home). A file whose mode cannot be set is not
left behind.

Rules (every one of them leaves the earlier folder untouched):

- First start only (no record yet): every regular file at the top of the
  earlier folder (settings, workspaces, projects, sign-in keys, ...) that the
  new folder lacks is copied, and so is every ``sessions/_*.json``
  bookkeeping file except the index. At the top level and in ``sessions/``,
  logs, caches, lock and address files, temporary files, backups, the index
  and the two journal folders are the engine's own scratch and are never
  copied.
- Every start, the person's own files in the other subfolders (attachments,
  uploads, ...), whatever they are called: a file the new folder lacks is
  copied; a file the earlier version changed since it was brought over
  (size or modification time) is copied again while the copy here is still
  exactly what was brought over, which also repairs a file caught while the
  earlier version was still writing it. Nothing the person changed here is
  overwritten, nothing is deleted.
- Every start, each conversation ``sessions/<id>.json`` by content hash,
  recorded in ``sessions/_brought_over.json`` (an underscore name, which the
  server never reads as a conversation):
  never brought over -> copied; brought over and unchanged since -> left alone
  (so a conversation deleted here stays deleted); changed in the earlier
  version while the copy here is exactly what was brought over -> the copy is
  replaced; changed in the earlier version while the copy here changed too or
  is gone -> the earlier version comes in as a separate conversation (new id,
  title "<title> (earlier version)"), and later changes update that one
  separate copy while it is untouched here. What this version wrote is never
  replaced. A file that is not a JSON object naming its own id is skipped and
  looked at again next start.
- If the record exists but cannot be read, no conversation is copied or
  replaced (a damaged record must not bring back what was deleted here) and
  the log says so; files and first-start copies still follow their rules.
- If anything was copied, replaced or added, ``sessions/_index.json`` is removed
  so start-up rebuilds it from the files.

Standard library only: this runs before the rest of the server is imported.
"""

import hashlib
import json
import os
import stat
import sys
import threading
import time
import uuid
from pathlib import Path

# The copy never keeps the server from starting: an earlier folder that does
# not answer within REACH_SECONDS (an unmounted or hung volume) is skipped for
# this start, and a copy still running after COPY_SECONDS stops and goes on
# at the next start (the record makes that safe).
REACH_SECONDS = 10.0
COPY_SECONDS = 120.0
RECORD_FILE = "_brought_over.json"
RECORD_VERSION = 2
SEPARATE_SUFFIX = " (earlier version)"
INDEX_FILE = "_index.json"
DIR_MODE = 0o700
FILE_MODE = 0o600

_SAFE_ID_CHARS = frozenset("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-")
_SKIP_TOP_DIRS = {"sessions", "workspace", "__pycache__"}
_SKIP_SESSION_DIRS = {"_run_journal", "_turn_journal"}
_NEVER_FILES = {INDEX_FILE, "models_cache.json", RECORD_FILE}


class RecordUnreadable(RuntimeError):
    """The record exists but cannot be read."""


def _engine_scratch(name):
    """The engine's own files at the top level and in ``sessions/``: logs,
    caches, the lock and address, temporary files, backups, the index, this
    record. Never applied to the person's own files in other folders."""
    return (
        name in _NEVER_FILES
        or name.endswith(".log")
        or name.endswith(".bak")
        or ".tmp" in name
        or name.startswith(".server.")
    )


def _safe_id(sid):
    return bool(sid) and isinstance(sid, str) and len(sid) <= 128 and all(c in _SAFE_ID_CHARS for c in sid)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _same_folder(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


# ── Private files and folders ───────────────────────────────────────────────

_modes_apply = None
_mode_note_printed = False


def _note_modes(where, exc=None):
    """Say once that this storage keeps no mode bits (FAT, exFAT, NTFS on a
    Mac) or refuses them; the folder is then only as private as the disk."""
    global _modes_apply, _mode_note_printed
    _modes_apply = False
    if not _mode_note_printed:
        _mode_note_printed = True
        reason = f" ({exc})" if exc else ""
        print(
            f"[!!] Amelia could not make {where} private to you{reason}. "
            "This disk keeps no file permissions, so Amelia's folder is only as private as the disk itself.",
            file=sys.stderr, flush=True,
        )


def _set_mode(path, mode):
    """chmod, checking that the mode stuck. Returns False (and notes it once)
    when this storage does not keep modes; raises nothing."""
    global _modes_apply
    if os.name == "nt" or _modes_apply is False:
        return False
    try:
        os.chmod(path, mode)
        stuck = stat.S_IMODE(os.stat(path).st_mode) == mode
    except OSError as exc:
        _note_modes(path, exc)
        return False
    if not stuck:
        _note_modes(path)
        return False
    _modes_apply = True
    return True


def make_private_dir(path):
    """Create ``path`` and its missing parents owner-only (0700), and tighten
    ``path`` itself to 0700 when it already existed. Folders that already
    existed above it are left as they are. A disk that keeps no modes is
    noted once; only a folder that cannot be created raises."""
    path = Path(path)
    missing = []
    current = path
    while not current.exists() and current.parent != current:
        missing.append(current)
        current = current.parent
    for folder in reversed(missing):
        os.mkdir(folder, DIR_MODE)
        _set_mode(folder, DIR_MODE)
    _set_mode(path, DIR_MODE)


def tighten_state_folder(state):
    """Desktop: every folder under the state folder 0700 and every file 0600,
    except the person's own ``workspace`` folder. Best effort, once per
    start; a disk without modes is noted once."""
    if os.environ.get("AMELIA_DESKTOP") != "1" or os.name == "nt":
        return
    state = Path(state)
    if not state.is_dir():
        return
    _set_mode(state, DIR_MODE)
    for root, dirs, files in os.walk(state):
        if _modes_apply is False:
            return
        dirs[:] = [d for d in dirs if not (Path(root) == state and d == "workspace")]
        for name in dirs:
            folder = Path(root) / name
            if not folder.is_symlink():
                _set_mode(folder, DIR_MODE)
        for name in files:
            file = Path(root) / name
            if not file.is_symlink() and file.is_file():
                _set_mode(file, FILE_MODE)


def _write_private(target, data):
    """Write ``data`` next to ``target`` as a file that is 0600 from the moment
    it exists, and move it into place in one step. Only a file this call
    created is ever removed. Raises OSError (including when the mode cannot
    be set; then nothing is left behind)."""
    make_private_dir(target.parent)
    temp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt" and _modes_apply is not False:
            # Created 0600 above; a chmod that fails outright means the file
            # may be readable by others: it is not left behind.
            os.chmod(temp, FILE_MODE)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _stamp(st):
    return [st.st_size, st.st_mtime_ns]


def _read_stable(source):
    """The bytes of ``source`` and its stamp, or None when it changed while
    being read (the earlier version was still writing it: next start)."""
    before = os.stat(source)
    data = source.read_bytes()
    after = os.stat(source)
    if _stamp(before) != _stamp(after) or len(data) != after.st_size:
        return None
    return data, _stamp(after)


# ── The record ──────────────────────────────────────────────────────────────

def _load_record(path):
    """The record as {"sessions": {...}, "files": {...}}, {} when there is
    none yet; RecordUnreadable when it exists but cannot be read."""
    if not path.exists():
        return {"sessions": {}, "files": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RecordUnreadable(str(exc)) from exc
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        raise RecordUnreadable("not a record")
    sessions = {}
    for sid, entry in data["sessions"].items():
        if isinstance(entry, str):  # version 1
            sessions[str(sid)] = {"hash": entry}
        elif isinstance(entry, dict) and isinstance(entry.get("hash"), str):
            sessions[str(sid)] = {
                key: entry[key] for key in ("hash", "fork", "fork_hash") if isinstance(entry.get(key), str)
            }
    files = data.get("files")
    files = {str(k): v for k, v in files.items()} if isinstance(files, dict) else {}
    return {"sessions": sessions, "files": files}


def _save_record(path, record):
    payload = {
        "version": RECORD_VERSION,
        "sessions": dict(sorted(record["sessions"].items())),
        "files": dict(sorted(record["files"].items())),
    }
    _write_private(path, json.dumps(payload, indent=1).encode("utf-8"))


# ── Files ───────────────────────────────────────────────────────────────────

def _copy_if_absent(source, target):
    """Copy a regular file where the new folder has none (first-start rule for
    the engine's own top-level files). False when it was already there or
    could not be read or written privately."""
    if os.path.lexists(target):
        return False
    try:
        if not source.is_file() or source.is_symlink():
            return False
        read = _read_stable(source)
        if read is None:
            return False
        _write_private(target, read[0])
    except OSError:
        return False
    return True


def _bring_over_files(source, target, rel, files, result):
    """The person's own files under ``source`` (attachments, uploads, ...):
    every regular file, whatever its name. Copied where missing; copied again
    when the earlier version changed it and the copy here is still what was
    brought over. ``files`` is the record of what was brought over, by
    relative path."""
    try:
        entries = list(os.scandir(source))
    except OSError:
        return
    for entry in entries:
        name = entry.name
        path = f"{rel}/{name}" if rel else name
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if name == "__pycache__":
                    continue
                _bring_over_files(Path(entry.path), target / name, path, files, result)
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            src_stamp = _stamp(entry.stat(follow_symlinks=False))
            recorded = files.get(path)
            if recorded is not None and not isinstance(recorded, dict):
                recorded = {}
            dest = target / name
            here = os.lstat(dest) if os.path.lexists(dest) else None
            if here is not None and recorded is None:
                continue  # already here, never brought over: the person's
            if here is None and recorded is not None:
                continue  # brought over once and deleted here: stays deleted
            if here is not None and recorded.get("src") == src_stamp:
                continue  # unchanged there
            if here is not None and recorded.get("dst") != _stamp(here):
                continue  # changed here: never overwritten
            if result["deadline"] is not None and time.monotonic() > result["deadline"]:
                result["out_of_time"] = True
                return
            read = _read_stable(Path(entry.path))
            if read is None:
                result["unstable"] += 1
                continue  # still being written there: next start
            data, src_stamp = read
            _write_private(dest, data)
            files[path] = {"src": src_stamp, "dst": _stamp(os.lstat(dest))}
            result["files"] += 1
            result["changed"] = True
        except OSError:
            result["skipped"] += 1
            continue


# ── Conversations ───────────────────────────────────────────────────────────

def _conversation(data, sid):
    """The parsed conversation when ``data`` is a JSON object naming ``sid``
    as its own id, else None (damage, or not a conversation)."""
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("session_id") != sid:
        return None
    return parsed


def _separate_bytes(parsed, new_id):
    copy = dict(parsed)
    copy["session_id"] = new_id
    title = copy.get("title")
    title = title if isinstance(title, str) and title.strip() else "Untitled"
    if not title.endswith(SEPARATE_SUFFIX):
        title += SEPARATE_SUFFIX
    copy["title"] = title
    # A share token names exactly one conversation; the copy gets none.
    copy.pop("share_token", None)
    copy.pop("share_created_at", None)
    return json.dumps(copy, ensure_ascii=False, indent=2).encode("utf-8")


def _separate_copy(parsed, new_sessions, entry):
    """Write the earlier version's conversation beside the one here: into the
    one separate copy made before, while that copy is still what was written
    there, else under a new id. Records the copy. Returns its id."""
    fork = entry.get("fork")
    fork_hash = entry.get("fork_hash")
    if fork and fork_hash:
        target = new_sessions / f"{fork}.json"
        try:
            here = target.read_bytes() if target.exists() else None
        except OSError:
            here = None
        if here is not None and _sha256(here) == fork_hash:
            data = _separate_bytes(parsed, fork)
            _write_private(target, data)
            entry["fork_hash"] = _sha256(data)
            return fork
    while True:
        new_id = uuid.uuid4().hex[:12]
        target = new_sessions / f"{new_id}.json"
        if not target.exists():
            break
    data = _separate_bytes(parsed, new_id)
    _write_private(target, data)
    entry["fork"] = new_id
    entry["fork_hash"] = _sha256(data)
    return new_id


def _bring_over_sessions(old_sessions, new_sessions, first_start, record, result):
    recorded = record["sessions"]
    try:
        entries = sorted(os.scandir(old_sessions), key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        name = entry.name
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        if _engine_scratch(name) or not name.endswith(".json"):
            continue
        if result["deadline"] is not None and time.monotonic() > result["deadline"]:
            result["out_of_time"] = True
            return
        if name.startswith("_"):
            # Bookkeeping this version then keeps itself (deleted-session
            # tombstones and the like): once, so a conversation deleted in the
            # earlier version is not brought back by other means.
            if first_start and _copy_if_absent(Path(entry.path), new_sessions / name):
                result["bookkeeping"] += 1
                result["changed"] = True
            continue
        if name.startswith("."):
            continue
        sid = name[: -len(".json")]
        if not _safe_id(sid):
            continue
        try:
            read = _read_stable(Path(entry.path))
        except OSError:
            result["skipped"] += 1
            continue
        if read is None:
            result["unstable"] += 1
            continue
        data = read[0]
        parsed = _conversation(data, sid)
        if parsed is None:
            result["skipped"] += 1
            continue
        digest = _sha256(data)
        entry_record = recorded.get(sid)
        target = new_sessions / name
        if entry_record is None:
            if target.exists():
                # Already here without ever being brought over (the same id
                # on both sides): what is here stays; remember the earlier
                # version as seen so it is not copied in later.
                recorded[sid] = {"hash": digest}
                continue
            try:
                _write_private(target, data)
            except OSError:
                result["skipped"] += 1
                continue
            recorded[sid] = {"hash": digest}
            result["copied"] += 1
            result["changed"] = True
            continue
        if entry_record.get("hash") == digest:
            continue
        # The earlier version changed it since it was brought over.
        try:
            here = target.read_bytes() if target.exists() else None
        except OSError:
            here = None
        try:
            if here is not None and _sha256(here) == entry_record.get("hash"):
                _write_private(target, data)
                result["replaced"] += 1
            else:
                _separate_copy(parsed, new_sessions, entry_record)
                result["separate"] += 1
        except OSError:
            result["skipped"] += 1
            continue
        entry_record["hash"] = digest
        result["changed"] = True


# ── Entry points ────────────────────────────────────────────────────────────

def _fresh_result():
    return {
        "copied": 0, "replaced": 0, "separate": 0, "skipped": 0, "unstable": 0,
        "bookkeeping": 0, "files": 0, "first_start": False, "index_reset": False,
        "changed": False, "record_unreadable": False, "unreachable": False,
        "out_of_time": False, "deadline": None,
    }


def _reachable(folder, seconds=REACH_SECONDS):
    """Does the earlier folder answer a directory listing within ``seconds``?
    Asked on a thread, so a hung volume costs the start at most ``seconds``."""
    answer = []

    def probe():
        try:
            answer.append(Path(folder).is_dir() and os.scandir(folder) is not None)
        except OSError:
            answer.append(False)

    thread = threading.Thread(target=probe, name="earlier-folder-probe", daemon=True)
    thread.start()
    thread.join(seconds)
    return bool(answer) and answer[0]


def bring_over(state, earlier, seconds=COPY_SECONDS):
    """Bring the earlier version's files into ``state`` from ``earlier``
    following the rules above. Returns what happened. Writes only inside
    ``state``, privately; never raises for a damaged earlier folder; never
    takes longer than about ``seconds`` (what is left waits for the next
    start) and skips an earlier folder that does not answer."""
    state, earlier = Path(state), Path(earlier)
    result = _fresh_result()
    if not _reachable(earlier):
        result["unreachable"] = True
        print(
            f"[!!] The earlier version's folder {earlier} did not answer; its conversations "
            "will be brought over at a later start.",
            file=sys.stderr, flush=True,
        )
        return result
    if not earlier.is_dir() or (state.exists() and _same_folder(state, earlier)):
        return result
    result["deadline"] = time.monotonic() + seconds if seconds else None
    new_sessions = state / "sessions"
    old_sessions = earlier / "sessions"
    record_path = new_sessions / RECORD_FILE
    make_private_dir(new_sessions)
    try:
        record = _load_record(record_path)
    except RecordUnreadable as exc:
        print(
            f"[!!] The record of what was brought over from the earlier version cannot be read "
            f"({exc}); no conversation is copied or replaced until it can. Files still come over.",
            file=sys.stderr, flush=True,
        )
        record = None
        result["record_unreadable"] = True
    first_start = record is not None and not record_path.exists()
    result["first_start"] = first_start
    files_record = record["files"] if record is not None else {}

    try:
        top = list(os.scandir(earlier))
    except OSError:
        top = []
    for entry in top:
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in _SKIP_TOP_DIRS:
                    continue
                _bring_over_files(Path(entry.path), state / entry.name, entry.name, files_record, result)
            elif first_start and entry.is_file(follow_symlinks=False) and not _engine_scratch(entry.name):
                if _copy_if_absent(Path(entry.path), state / entry.name):
                    result["files"] += 1
        except OSError:
            continue

    if record is not None and old_sessions.is_dir():
        _bring_over_sessions(old_sessions, new_sessions, first_start, record, result)
    if record is not None and (first_start or result["changed"]):
        try:
            _save_record(record_path, record)
        except OSError as exc:
            print(f"[!!] Could not record what was brought over: {exc}", file=sys.stderr, flush=True)
    if result["changed"]:
        try:
            os.remove(new_sessions / INDEX_FILE)
            result["index_reset"] = True
        except FileNotFoundError:
            result["index_reset"] = True
        except OSError:
            pass
    if result["out_of_time"]:
        print(
            "[!!] Bringing the earlier version's conversations over took longer than "
            f"{int(seconds)} seconds; the rest comes over at the next start.",
            file=sys.stderr, flush=True,
        )
    result.pop("deadline", None)
    return result


def bring_over_from_environment(state):
    """What server.py calls: only for the desktop app, only when the app named
    the earlier folder, and never when it is the same folder."""
    if os.environ.get("AMELIA_DESKTOP") != "1":
        return None
    earlier = os.environ.get("AMELIA_EARLIER_STATE_DIR", "").strip()
    if not earlier:
        return None
    try:
        result = bring_over(Path(state), Path(earlier).expanduser())
    except Exception as exc:  # never keep the server from starting
        print(f"[!!] Could not bring over the earlier version's conversations: {exc}", file=sys.stderr, flush=True)
        return None
    moved = result["copied"] + result["replaced"] + result["separate"] + result["files"] + result["bookkeeping"]
    if moved:
        print(
            f"[ok] Brought over from the earlier version: {result['copied']} conversations copied, "
            f"{result['replaced']} updated, {result['separate']} kept separately, "
            f"{result['files'] + result['bookkeeping']} other files.",
            flush=True,
        )
    return result

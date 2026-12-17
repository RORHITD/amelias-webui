"""Bring an earlier version's conversations into Amelia's own folder.

Desktop 0.2.7 writes only its own state folder (``HERMES_WEBUI_STATE_DIR``,
handed to it by the app). Desktop 0.2.6 wrote ``~/.hermes/webui`` and took no
lock, so a 0.2.6 server may still be running and writing there until the
computer restarts. The two must never write one file, so nothing here ever
writes, renames or removes anything in the earlier folder: it is only read.

``bring_over(state, earlier)`` runs once per server start, right after the
server has taken the lock on its own folder and before it imports anything
that writes, so the one server is the only writer of the new folder.

Rules (every one of them leaves the earlier folder untouched):

- First start only (no record yet): every regular file at the top of the
  earlier folder (settings, workspaces, projects, sign-in keys, ...) that the
  new folder lacks is copied with its mode, and so is every ``sessions/_*.json``
  bookkeeping file except the index. Logs, caches, lock and address files,
  temporary files, backups, the index and the two journal folders are never
  copied.
- Every start: files in the other subfolders (attachments, uploads, ...) that
  the new folder lacks are copied. Nothing is overwritten, nothing deleted.
- Every start, each conversation ``sessions/<id>.json`` by content hash,
  recorded in ``sessions/_brought_over.json`` (an underscore name, which the
  server never reads as a conversation):
  never brought over -> copied; brought over and unchanged since -> left alone
  (so a conversation deleted here stays deleted); changed in the earlier
  version while the copy here is exactly what was brought over -> the copy is
  replaced; changed in the earlier version while the copy here changed too or
  is gone -> the earlier version comes in as a separate conversation (new id,
  title "<title> (earlier version)"). What this version wrote is never replaced.
  A file that is not a JSON object naming its own id is skipped and looked at
  again next start.
- If anything was copied, replaced or added, ``sessions/_index.json`` is removed
  so start-up rebuilds it from the files.

Standard library only: this runs before the rest of the server is imported.
"""

import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

RECORD_FILE = "_brought_over.json"
RECORD_VERSION = 1
SEPARATE_SUFFIX = " (earlier version)"
INDEX_FILE = "_index.json"

_SAFE_ID_CHARS = frozenset("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-")
_SKIP_TOP_DIRS = {"sessions", "workspace", "__pycache__"}
_SKIP_SESSION_DIRS = {"_run_journal", "_turn_journal"}
_NEVER_FILES = {INDEX_FILE, "models_cache.json", RECORD_FILE}


def _never(name):
    """Files that carry no conversation and must not be copied: logs, caches,
    the lock and address, temporary files, backups, the index, this record."""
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


def _write_atomically(target, data, mode=None):
    """Write ``data`` next to ``target`` and move it into place in one step.
    Only a file this call created is ever removed."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(temp, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            try:
                os.chmod(temp, mode)
            except OSError:
                pass
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _copy_if_absent(source, target):
    """Copy a regular file where the new folder has none. False when it was
    already there or could not be read."""
    if target.exists() or os.path.lexists(target):
        return False
    try:
        if not source.is_file() or source.is_symlink():
            return False
        data = source.read_bytes()
        mode = source.stat().st_mode & 0o777
    except OSError:
        return False
    try:
        _write_atomically(target, data, mode)
    except OSError:
        return False
    return True


def _copy_tree_new_files(source, target, skip_dirs=()):
    """Every regular file under ``source`` that ``target`` lacks, recursively.
    Links are not followed. Returns how many files were copied."""
    copied = 0
    try:
        entries = list(os.scandir(source))
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in skip_dirs or entry.name == "__pycache__":
                    continue
                copied += _copy_tree_new_files(Path(entry.path), target / entry.name, skip_dirs)
            elif entry.is_file(follow_symlinks=False) and not _never(entry.name):
                if _copy_if_absent(Path(entry.path), target / entry.name):
                    copied += 1
        except OSError:
            continue
    return copied


def _load_record(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        return None
    return {str(k): str(v) for k, v in data["sessions"].items()}


def _save_record(path, sessions):
    payload = {"version": RECORD_VERSION, "sessions": dict(sorted(sessions.items()))}
    _write_atomically(path, json.dumps(payload, indent=1).encode("utf-8"))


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


def _separate_copy(parsed, new_sessions):
    """Write the earlier version's conversation beside the one here, under a
    new id it cannot collide with. Returns the new id."""
    while True:
        new_id = uuid.uuid4().hex[:12]
        target = new_sessions / f"{new_id}.json"
        if not target.exists():
            break
    copy = dict(parsed)
    copy["session_id"] = new_id
    title = copy.get("title")
    title = title if isinstance(title, str) and title.strip() else "Untitled"
    copy["title"] = title + SEPARATE_SUFFIX
    # A share token names exactly one conversation; the copy gets none.
    copy.pop("share_token", None)
    copy.pop("share_created_at", None)
    _write_atomically(target, json.dumps(copy, ensure_ascii=False, indent=2).encode("utf-8"))
    return new_id


def _bring_over_sessions(old_sessions, new_sessions, first_start, record_path):
    recorded = _load_record(record_path) or {}
    result = {"copied": 0, "replaced": 0, "separate": 0, "skipped": 0, "bookkeeping": 0}
    try:
        entries = sorted(os.scandir(old_sessions), key=lambda e: e.name)
    except OSError:
        return result, recorded, False
    changed = False
    for entry in entries:
        name = entry.name
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        if _never(name) or not name.endswith(".json"):
            continue
        if name.startswith("_"):
            # Bookkeeping this version then keeps itself (deleted-session
            # tombstones and the like): once, so a conversation deleted in the
            # earlier version is not brought back by other means.
            if first_start and _copy_if_absent(Path(entry.path), new_sessions / name):
                result["bookkeeping"] += 1
                changed = True
            continue
        if name.startswith("."):
            continue
        sid = name[: -len(".json")]
        if not _safe_id(sid):
            continue
        try:
            data = Path(entry.path).read_bytes()
        except OSError:
            result["skipped"] += 1
            continue
        parsed = _conversation(data, sid)
        if parsed is None:
            result["skipped"] += 1
            continue
        digest = _sha256(data)
        before = recorded.get(sid)
        target = new_sessions / name
        if before is None:
            if target.exists():
                # Already here without ever being brought over (the same id
                # on both sides): what is here stays; remember the earlier
                # version as seen so it is not copied in later.
                recorded[sid] = digest
                continue
            try:
                _write_atomically(target, data)
            except OSError:
                result["skipped"] += 1
                continue
            recorded[sid] = digest
            result["copied"] += 1
            changed = True
            continue
        if before == digest:
            continue
        # The earlier version changed it since it was brought over.
        try:
            here = target.read_bytes() if target.exists() else None
        except OSError:
            here = None
        if here is not None and _sha256(here) == before:
            try:
                _write_atomically(target, data)
            except OSError:
                result["skipped"] += 1
                continue
            result["replaced"] += 1
        else:
            try:
                _separate_copy(parsed, new_sessions)
            except OSError:
                result["skipped"] += 1
                continue
            result["separate"] += 1
        recorded[sid] = digest
        changed = True
    return result, recorded, changed


def bring_over(state, earlier):
    """Bring the earlier version's files into ``state`` from ``earlier``
    following the rules above. Returns what happened. Writes only inside
    ``state``; never raises for a damaged earlier folder."""
    state, earlier = Path(state), Path(earlier)
    nothing = {
        "copied": 0, "replaced": 0, "separate": 0, "skipped": 0, "bookkeeping": 0,
        "files": 0, "first_start": False, "index_reset": False,
    }
    if not earlier.is_dir() or (state.exists() and _same_folder(state, earlier)):
        return nothing
    new_sessions = state / "sessions"
    old_sessions = earlier / "sessions"
    record_path = new_sessions / RECORD_FILE
    first_start = not record_path.exists()
    new_sessions.mkdir(parents=True, exist_ok=True)

    files = 0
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
                files += _copy_tree_new_files(Path(entry.path), state / entry.name)
            elif first_start and entry.is_file(follow_symlinks=False) and not _never(entry.name):
                if _copy_if_absent(Path(entry.path), state / entry.name):
                    files += 1
        except OSError:
            continue

    result = dict(nothing)
    result["files"] = files
    result["first_start"] = first_start
    recorded = {}
    changed = False
    if old_sessions.is_dir():
        sessions_result, recorded, changed = _bring_over_sessions(
            old_sessions, new_sessions, first_start, record_path
        )
        result.update(sessions_result)
    if first_start or changed:
        try:
            _save_record(record_path, recorded)
        except OSError as exc:
            print(f"[!!] Could not record what was brought over: {exc}", file=sys.stderr, flush=True)
    if changed:
        try:
            os.remove(new_sessions / INDEX_FILE)
            result["index_reset"] = True
        except FileNotFoundError:
            result["index_reset"] = True
        except OSError:
            pass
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

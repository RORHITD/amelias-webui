"""One server per conversation folder, decided by the operating system.

server.py takes an exclusive lock on ``<sessions>/.server.lock`` as the very
first thing it does when run, before configuration, settings, workspaces or
recovery are even imported, and holds it for its whole life (``fcntl.flock``
on Unix, ``LockFile`` through ``msvcrt.locking`` on Windows). The operating
system releases it when the process exits or crashes, so there is never a
stale lock. Children do not inherit it (PEP 446).

- A server that cannot take the lock has changed nothing and exits with
  ``IN_USE_EXIT``.
- A conversation folder on a network or shared file system is refused with
  ``UNSUPPORTED_EXIT``: a lock there may exclude only processes on one
  computer (Linux ``local_lock=flock``), so one writer cannot be guaranteed.
- Once running, every file operation inside the folder (open, replace,
  rename, remove, ...) passes an interpreter audit hook that refuses it if the
  folder at that path is no longer the one this process locked (moved,
  replaced or relinked). A watchdog also stops the server within a second.
  On Windows the operating system already refuses to move a folder while
  the lock file is open in it.

While it holds the lock, the server publishes where it listens in
``<sessions>/.server.address``; that file means something only while the lock
is held. The desktop app and the terminal read the same lock
(amelia_connector::store::held_by_server) instead of guessing which
processes might be servers.

This module imports nothing that writes: only the standard library and
api.paths (pure path helpers).
"""

import os
import sys
import threading
import time
from pathlib import Path

LOCK_FILE = ".server.lock"
ADDRESS_FILE = ".server.address"
IN_USE_EXIT = 75
UNSUPPORTED_EXIT = 78
IN_USE_MESSAGE = (
    "Another copy of Amelia is using these conversations. "
    "Close it, or restart your computer, then try again."
)
UNSUPPORTED_MESSAGE = (
    "Amelia keeps conversations only on this computer's own disk. "
    "Move the conversation folder off the network or shared drive, then try again."
)
MOVED_MESSAGE = "The conversation folder moved while Amelia was starting. Start Amelia again."

_current = None


class FolderInUse(RuntimeError):
    exit_code = IN_USE_EXIT


class UnsupportedFolder(RuntimeError):
    exit_code = UNSUPPORTED_EXIT


def state_dir():
    """The WebUI state folder, exactly as api/config.py uses it (config takes
    it from here). Computing it writes nothing."""
    from api import paths

    home = Path(os.getenv("HERMES_HOME") or paths._platform_default_hermes_home()).expanduser()
    return Path(os.getenv("HERMES_WEBUI_STATE_DIR", str(home / "webui"))).expanduser().resolve()


def session_dir():
    """The conversation folder, resolved once through every link."""
    return (state_dir() / "sessions").resolve()


# ── Storage that can carry a lock for one writer ───────────────────────────

_NETWORK_TYPES = {
    "nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "smbfs", "9p", "ceph", "glusterfs",
    "lustre", "afs", "gpfs", "ncpfs", "ncp", "davfs", "coda", "beegfs", "ocfs2",
    "gfs2", "orangefs", "fuse.sshfs", "fuse.rclone", "fuse.s3fs", "fuse.gcsfuse",
    "fuse.glusterfs", "fuse.cephfs", "fuse.davfs2", "afpfs", "webdav",
}


def _linux_fs_type(path, mountinfo="/proc/self/mountinfo"):
    """The type of the file system holding ``path``, from mountinfo."""
    best, kind = "", None
    with open(mountinfo, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            left, sep, right = line.partition(" - ")
            fields = left.split()
            if not sep or len(fields) < 5:
                continue
            point = fields[4].replace("\\040", " ")
            inside = path == point or path.startswith(point.rstrip("/") + "/")
            if inside and len(point) >= len(best):
                best, kind = point, right.split()[0]
    return kind


def _macos_is_local(path):
    """MNT_LOCAL from statfs: False for network file systems (nfs, smbfs,
    afpfs, webdav). None when the check itself cannot run."""
    import ctypes
    import platform

    class Statfs(ctypes.Structure):
        _fields_ = [
            ("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32),
            ("f_blocks", ctypes.c_uint64), ("f_bfree", ctypes.c_uint64),
            ("f_bavail", ctypes.c_uint64), ("f_files", ctypes.c_uint64),
            ("f_ffree", ctypes.c_uint64), ("f_fsid", ctypes.c_int32 * 2),
            ("f_owner", ctypes.c_uint32), ("f_type", ctypes.c_uint32),
            ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
            ("f_fstypename", ctypes.c_char * 16), ("f_mntonname", ctypes.c_char * 1024),
            ("f_mntfromname", ctypes.c_char * 1024), ("f_flags_ext", ctypes.c_uint32),
            ("f_reserved", ctypes.c_uint32 * 7),
        ]

    libc = ctypes.CDLL(None, use_errno=True)
    name = "statfs" if platform.machine() == "arm64" else "statfs$INODE64"
    statfs = getattr(libc, name)
    statfs.argtypes = [ctypes.c_char_p, ctypes.POINTER(Statfs)]
    info = Statfs()
    if statfs(os.fsencode(path), ctypes.byref(info)) != 0:
        return None
    return bool(info.f_flags & 0x00001000)  # MNT_LOCAL


def _windows_is_local(path):
    import ctypes

    if path.startswith("\\\\"):
        return False  # \\server\share
    root = os.path.splitdrive(path)[0] + "\\"
    get_type = ctypes.windll.kernel32.GetDriveTypeW
    get_type.argtypes = [ctypes.c_wchar_p]
    return get_type(root) != 4  # DRIVE_REMOTE


def storage_is_local(path):
    """False when ``path`` is on a network or shared file system. A check that
    cannot run at all (no mountinfo, no statfs) counts as local: the local
    disk is by far the common case and refusing it would stop every start."""
    real = _plain(os.path.realpath(path))
    try:
        if os.name == "nt":
            return _windows_is_local(real)
        if sys.platform == "darwin":
            return _macos_is_local(real) is not False
        if sys.platform.startswith("linux"):
            return _linux_fs_type(real) not in _NETWORK_TYPES
    except (OSError, AttributeError, ValueError):
        return True
    return True


# ── The lock ────────────────────────────────────────────────────────────────

def _try_lock(handle):
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


class Held:
    """The lock on one conversation folder, for the life of this process."""

    def __init__(self, directory, handle):
        self.directory = directory
        self._handle = handle
        # Read the same way still_ours reads it (Windows reports file IDs
        # through stat and fstat differently on some versions).
        self._identity = _file_identity(os.stat(directory / LOCK_FILE))
        if os.name != "nt" and self._identity != _file_identity(os.fstat(handle.fileno())):
            raise FolderInUse(MOVED_MESSAGE)

    def still_ours(self):
        """Is the lock file at the folder's path still the one this process
        holds? False once the folder was moved, replaced or relinked."""
        try:
            return _file_identity(os.stat(self.directory / LOCK_FILE)) == self._identity
        except OSError:
            return False

    def publish(self, host, port):
        """Say where this server listens (atomic replace). Best effort: the
        app that started this server already knows where it is."""
        try:
            self._publish(host, port)
        except OSError as exc:
            print(f"[!!] Could not record where this server listens: {exc}", file=sys.stderr, flush=True)

    def _publish(self, host, port):
        if host in ("", "0.0.0.0"):
            host = "127.0.0.1"
        elif host == "::":
            host = "::1"
        address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        temp = self.directory / f"{ADDRESS_FILE}.{os.getpid()}.tmp"
        temp.write_text(address + "\n", encoding="ascii")
        os.replace(temp, self.directory / ADDRESS_FILE)

    def close(self):
        global _current
        if _current is self:
            _current = None
        self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _plain(path):
    """A path for comparison: no Windows long-path prefix, and the case
    Windows ignores."""
    path = str(path)
    if path.startswith("\\\\?\\"):
        path = path[4:]
    return os.path.normcase(path)


def _file_identity(st):
    return (st.st_dev, st.st_ino)


def hold(directory, wait=10.0):
    """Take this folder's lock. Raises FolderInUse (another holder) or
    UnsupportedFolder (network storage) having changed nothing: an existing
    folder and lock file are only opened. ``directory`` must be the folder's
    real path (session_dir()).

    Waits up to ``wait`` seconds, because a server restarting itself on
    Windows starts its replacement before the old process has exited.
    """
    global _current
    directory = Path(directory)
    existing = directory
    while not existing.exists() and existing.parent != existing:
        existing = existing.parent
    if not storage_is_local(existing):
        raise UnsupportedFolder(UNSUPPORTED_MESSAGE)
    directory.mkdir(parents=True, exist_ok=True)
    if _plain(os.path.realpath(directory)) != _plain(os.path.normpath(str(directory))):
        raise FolderInUse(MOVED_MESSAGE)
    handle = (directory / LOCK_FILE).open("a+b")
    deadline = time.monotonic() + wait
    while True:
        try:
            _try_lock(handle)
            break
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                raise FolderInUse(IN_USE_MESSAGE) from None
            time.sleep(0.1)
    try:
        held = Held(directory, handle)
    except (OSError, FolderInUse):
        handle.close()
        raise FolderInUse(MOVED_MESSAGE) from None
    # A previous holder's address means nothing now (readers check the lock
    # and the server's identity anyway).
    try:
        os.remove(directory / ADDRESS_FILE)
    except OSError:
        pass
    _current = held
    return held


def hold_or_exit(directory):
    """hold(), or print the plain reason and exit with its code."""
    try:
        return hold(directory)
    except (FolderInUse, UnsupportedFolder) as exc:
        print(f"[!!] {exc}", flush=True)
        sys.exit(exc.exit_code)


def held_here():
    """True while this process holds its folder's lock and the folder at its
    path is still the one it locked."""
    current = _current
    return current is not None and current.still_ours()


# ── Keeping every file operation in the locked folder ───────────────────────

_ONE_PATH = {"open", "os.remove", "os.mkdir", "os.rmdir", "os.truncate", "os.chmod",
             "os.utime", "os.listdir", "os.scandir", "shutil.rmtree", "os.chown"}
_TWO_PATHS = {"os.rename", "os.replace", "os.link", "os.symlink", "shutil.move",
              "shutil.copyfile", "shutil.copytree"}


def _inside(root, path):
    if path is None or isinstance(path, int):
        return False
    try:
        text = os.fsdecode(os.fspath(path))
    except TypeError:
        return False
    text = _plain(os.path.abspath(text))
    return text == root or text.startswith(root.rstrip(os.sep) + os.sep)


def guard(held):
    """Refuse, from now on, every file operation inside the folder while the
    folder at its path is not the one this process locked. Installed once by
    server.main (audit hooks cannot be removed), never by tests in-process."""
    root = _plain(held.directory)

    def hook(event, args):
        if event in _ONE_PATH:
            paths = args[:1]
        elif event in _TWO_PATHS:
            paths = args[:2]
        else:
            return
        if any(_inside(root, p) for p in paths) and not held.still_ours():
            raise PermissionError(
                "The conversation folder was moved or replaced while this server "
                "was using it; nothing more is read or written there."
            )

    sys.addaudithook(hook)


def watch(held, interval=1.0, exit=os._exit):
    """Stop this server as soon as its folder is no longer the one it locked."""

    def run():
        while True:
            time.sleep(interval)
            if not held.still_ours():
                print(
                    "[!!] The conversation folder was moved or replaced while this "
                    "server was using it. Stopping so nothing is written to the "
                    "wrong place.",
                    file=sys.stderr,
                    flush=True,
                )
                exit(IN_USE_EXIT)
                return

    thread = threading.Thread(target=run, name="conversation-folder-watch", daemon=True)
    thread.start()
    return thread

"""One server per conversation folder, decided by the operating system.

server.py takes an exclusive lock on ``<sessions>/.server.lock`` as the very
first thing it does when run, before configuration, settings, workspaces or
recovery are even imported, and holds it until the process ends
(``fcntl.flock`` on Unix, ``LockFile`` through ``msvcrt.locking`` on Windows).
The operating system releases it when the process exits or crashes, so there
is never a stale lock and no thread can outlive it. Children do not inherit it
(PEP 446).

- A server that cannot take the lock has changed nothing and exits with
  ``IN_USE_EXIT``.
- A conversation folder on a network or shared file system, or on storage the
  check cannot classify, is refused with ``UNSUPPORTED_EXIT`` before anything is
  created: a lock there may exclude only processes on one computer (Linux
  ``local_lock=flock``), so one writer could not be guaranteed.
- The state folder path is resolved once, before the lock, and every later
  caller (api/config.py) gets that same path, so what was locked is what is
  used. A watchdog stops the server within a second if the folder at that path
  is no longer the one it locked (moved or replaced); Windows refuses the move
  outright while the lock file is open.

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
    "Check that the conversation folder is on this computer, then try again."
)
MOVED_MESSAGE = "The conversation folder moved while Amelia was starting. Start Amelia again."

_current = None
_state_dir = None


class FolderInUse(RuntimeError):
    exit_code = IN_USE_EXIT


class UnsupportedFolder(RuntimeError):
    exit_code = UNSUPPORTED_EXIT


def state_dir():
    """The WebUI state folder, exactly as api/config.py uses it (config takes
    it from here). Resolved once per process, before the lock is taken, so a
    link redirected later never moves what this process locked or writes.
    Computing it writes nothing."""
    global _state_dir
    if _state_dir is None:
        from api import paths

        home = Path(os.getenv("HERMES_HOME") or paths._platform_default_hermes_home()).expanduser()
        _state_dir = Path(os.getenv("HERMES_WEBUI_STATE_DIR", str(home / "webui"))).expanduser().resolve()
    return _state_dir


def session_dir():
    """The conversation folder, resolved once through every link."""
    return (state_dir() / "sessions").resolve()


def _forget_state_dir():
    """Tests only: compute the folder again from the environment."""
    global _state_dir
    _state_dir = None


# ── Storage that can carry a lock for one writer ───────────────────────────

_NETWORK_TYPES = {
    "nfs", "nfs4", "cifs", "smb", "smb2", "smb3", "smbfs", "9p", "ceph", "glusterfs",
    "lustre", "afs", "gpfs", "ncpfs", "ncp", "davfs", "coda", "beegfs", "ocfs2",
    "gfs2", "orangefs", "fuse.sshfs", "fuse.rclone", "fuse.s3fs", "fuse.gcsfuse",
    "fuse.glusterfs", "fuse.cephfs", "fuse.davfs2", "afpfs", "webdav",
}

# Linux file systems known to keep a flock to this computer. Anything not
# listed here (or above) is refused: a type the check does not know cannot be
# promised to hold one writer.
_LOCAL_TYPES = {
    "ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs", "bcachefs", "jfs",
    "reiserfs", "nilfs2", "tmpfs", "ramfs", "overlay", "ecryptfs", "fuseblk",
    "ntfs", "ntfs3", "vfat", "exfat", "msdos", "hfsplus", "ubifs", "erofs",
    "squashfs", "udf",
}

_MOUNTINFO_ESCAPES = {"\\040": " ", "\\011": "\t", "\\012": "\n", "\\134": "\\"}


def _unescape_mount(field):
    """mountinfo escapes space, tab, newline and backslash as octal."""
    out = []
    i = 0
    while i < len(field):
        piece = field[i:i + 4]
        if piece in _MOUNTINFO_ESCAPES:
            out.append(_MOUNTINFO_ESCAPES[piece])
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def _linux_fs_type(path, mountinfo="/proc/self/mountinfo"):
    """The type of the file system holding ``path``, from mountinfo; None when
    it cannot be read or no mount holds the path."""
    best, kind = None, None
    with open(mountinfo, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            left, sep, right = line.rstrip("\n").partition(" - ")
            fields = left.split(" ")
            tail = right.split(" ")
            if not sep or len(fields) < 5 or not tail or not tail[0]:
                continue
            point = _unescape_mount(fields[4])
            inside = path == point or path.startswith(point.rstrip("/") + "/")
            if inside and (best is None or len(point) >= len(best)):
                best, kind = point, tail[0]
    return kind


def _macos_is_local(path):
    """MNT_LOCAL from statfs: False for network file systems (nfs, smbfs,
    afpfs, webdav). None when the check itself cannot run."""
    import ctypes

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
    statfs = None
    for name in ("statfs$INODE64", "statfs"):
        try:
            statfs = getattr(libc, name)
            break
        except AttributeError:
            continue
    if statfs is None:
        return None
    statfs.argtypes = [ctypes.c_char_p, ctypes.POINTER(Statfs)]
    info = Statfs()
    if statfs(os.fsencode(path), ctypes.byref(info)) != 0:
        return None
    return bool(info.f_flags & 0x00001000)  # MNT_LOCAL


def _windows_is_local(path):
    """Fixed, removable and RAM disks only. A UNC path, a mapped share, an
    unknown type, a missing root and optical media are refused."""
    import ctypes

    if path.startswith("\\\\"):
        return False  # \\server\share
    root = os.path.splitdrive(path)[0] + "\\"
    get_type = ctypes.windll.kernel32.GetDriveTypeW
    get_type.argtypes = [ctypes.c_wchar_p]
    get_type.restype = ctypes.c_uint
    return get_type(root) in (2, 3, 6)  # DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_RAMDISK


def storage_is_local(path):
    """True only when ``path`` is on storage known to keep a lock to this
    computer. A network or shared file system, an unknown type, or a check
    that cannot run at all is False: nothing is written where one writer
    cannot be guaranteed."""
    real = _plain(os.path.realpath(path))
    try:
        if os.name == "nt":
            return bool(_windows_is_local(real))
        if sys.platform == "darwin":
            return _macos_is_local(real) is True
        if sys.platform.startswith("linux"):
            kind = _linux_fs_type(real)
            return kind is not None and kind in _LOCAL_TYPES and kind not in _NETWORK_TYPES
    except (OSError, AttributeError, ValueError):
        return False
    return False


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
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as handle:
            handle.write(address + "\n")
        os.replace(temp, self.directory / ADDRESS_FILE)

    def close(self):
        """Tests only. A running server never lets go of its folder: the
        operating system does, when the process ends."""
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
    UnsupportedFolder (storage that cannot carry one writer) having changed
    nothing: an existing folder and lock file are only opened. ``directory``
    must be the folder's real path (session_dir()).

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
    # Desktop: the folder and its parent (the state folder) are private to
    # the person, 0700, created so and tightened so on every start (the
    # earlier version kept all of this inside the engine's 0700 home). A
    # disk without mode bits is noted, never a reason not to start.
    from api import earlier_version

    if os.environ.get("AMELIA_DESKTOP") == "1":
        earlier_version.make_private_dir(directory.parent)
        earlier_version.make_private_dir(directory)
    else:
        directory.mkdir(parents=True, exist_ok=True)
    if _plain(os.path.realpath(directory)) != _plain(os.path.normpath(str(directory))):
        raise FolderInUse(MOVED_MESSAGE)
    handle = os.fdopen(os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600), "a+b")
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

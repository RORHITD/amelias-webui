"""One server per conversation folder, decided by the operating system.

The server takes an exclusive lock on ``<sessions>/.server.lock`` before it
does anything else and holds it for its whole life (``fcntl.flock`` on Unix,
``LockFile`` through ``msvcrt.locking`` on Windows). The operating system
releases it when the process exits or crashes, so there is never a stale
lock to clean up. Children do not inherit it (PEP 446).

A server that cannot take the lock writes nothing and exits with
``IN_USE_EXIT``. The desktop app and the terminal read the same lock
(amelia_connector::store::held_by_server) instead of guessing which
processes might be servers.

While it holds the lock, the server publishes where it listens in
``<sessions>/.server.address``. That file means something only while the lock
is held, so readers check the lock first.
"""

import os
import sys
import threading
import time
from pathlib import Path

LOCK_FILE = ".server.lock"
ADDRESS_FILE = ".server.address"
IN_USE_EXIT = 75
IN_USE_MESSAGE = (
    "Another copy of Amelia is using these conversations. "
    "Close it, or restart your computer, then try again."
)

_current = None


class FolderInUse(RuntimeError):
    pass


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
            handle.close()
            raise FolderInUse(
                "The conversation folder moved while Amelia was starting. Start Amelia again."
            )

    def still_ours(self):
        """Is the lock file at the folder's path still the one this process
        holds? False once the folder was moved, replaced or relinked: writes
        by path would then land in a folder this process does not hold."""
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
    """Take this folder's lock, or raise FolderInUse having written nothing
    but the (empty) lock file. ``directory`` must already be the folder's real
    path (api/config.py resolves SESSION_DIR once, through every link).

    Waits up to ``wait`` seconds, because a server restarting itself on
    Windows starts its replacement before the old process has exited.
    """
    global _current
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if _plain(os.path.realpath(directory)) != _plain(os.path.normpath(str(directory))):
        raise FolderInUse(
            "The conversation folder moved while Amelia was starting. Start Amelia again."
        )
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
    except OSError:
        handle.close()
        raise FolderInUse(
            "The conversation folder moved while Amelia was starting. Start Amelia again."
        ) from None
    # A previous holder's address means nothing now (readers check the lock
    # and the server's identity anyway).
    try:
        os.remove(directory / ADDRESS_FILE)
    except OSError:
        pass
    _current = held
    return held


def held_here():
    """True while this process holds its folder's lock and the folder at its
    path is still the one it locked."""
    current = _current
    return current is not None and current.still_ours()


def watch(held, interval=1.0, exit=os._exit):
    """Stop this server as soon as its folder is no longer the one it locked
    (moved, replaced or relinked underneath it). On Windows the operating
    system already refuses to move a folder with an open file in it."""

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

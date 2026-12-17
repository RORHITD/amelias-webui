"""The desktop server's own state files are the person's alone.

Desktop 0.2.7 keeps conversations, settings, the index and sign-in state in
its own folder (0700). Inside it, every file the server writes is created
0600 through these helpers, not through a process-wide umask: the agent and
the in-app terminal run in this process, and a umask would make every file
they create in the person's projects private too (review r7 #1). Outside
desktop mode the helpers open files exactly as ``open()`` would.
"""

import os


def desktop():
    return os.environ.get("AMELIA_DESKTOP") == "1"


def state_file_mode():
    """The mode for a new state file: 0600 for the desktop app, else the
    umask default."""
    return 0o600 if desktop() else 0o666


def _opener(path, flags):
    return os.open(path, flags, state_file_mode())


def open_state(path, mode="w", **kwargs):
    """``open()`` for one of the server's own state files."""
    return open(path, mode, opener=_opener, **kwargs)


def write_state_text(path, text, encoding="utf-8"):
    """``Path.write_text`` for one of the server's own state files."""
    with open_state(path, "w", encoding=encoding) as handle:
        handle.write(text)

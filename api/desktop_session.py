"""Project and carried-history validation for the desktop console."""

from collections import OrderedDict
import os
from pathlib import Path
import re
import stat
from threading import Lock
from uuid import UUID

_PROJECT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")


_CREATE_LOCK = Lock()
_created_projects = OrderedDict()
_MAX_CREATE_REPLAYS = 256


def project_workspace(slug, create, scope=None, request_id=None):
    if not isinstance(slug, str) or not _PROJECT.fullmatch(slug):
        raise ValueError("This project name could not be opened. Open the project and try again.")
    base = Path.home().resolve()
    root = base / "Amelia Projects"
    if scope:
        try:
            workspace = str(UUID(str(scope)))
        except ValueError:
            raise ValueError("This workspace could not be verified. Open it again before building.") from None
        root = root / "Companies" / workspace
    target = root / slug
    if target.resolve() != target:
        raise ValueError("This computer could not verify the project folder. Open the project and try again.")
    if create:
        try:
            request_id = UUID(str(request_id)) if request_id is not None else None
        except ValueError:
            raise ValueError("This project request could not be verified. Try again.") from None
        key = (target, request_id)
        with _CREATE_LOCK:
            if request_id is None or key not in _created_projects:
                try:
                    root.mkdir(parents=True, exist_ok=True)
                    target.mkdir()
                except FileExistsError:
                    raise ValueError("A project with this name already exists. Open it or choose a different name.") from None
                except OSError:
                    raise ValueError("Could not create the project folder. Check the computer's available space and try again.") from None
                if request_id is not None:
                    created = target.stat()
                    _created_projects[key] = (
                        created.st_dev, created.st_ino, getattr(created, "st_birthtime", None)
                    )
                    if len(_created_projects) > _MAX_CREATE_REPLAYS:
                        _created_projects.popitem(last=False)
            else:
                try:
                    current = target.stat()
                except OSError:
                    raise ValueError("This project moved. Open it and try again.") from None
                identity = (current.st_dev, current.st_ino, getattr(current, "st_birthtime", None))
                if identity != _created_projects[key]:
                    raise ValueError("A project with this name already exists. Open it or choose a different name.")
    if not target.is_dir() or target.resolve() != target:
        raise ValueError("This project isn't saved on this computer. Reconnect the computer that has its files.")
    return str(target)


def conversation_history(messages):
    if not isinstance(messages, list):
        return []
    history = []
    left = 100_000
    for row in reversed(messages[-200:]):
        if not isinstance(row, dict) or row.get("_error"):
            continue
        role, content = row.get("role"), row.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            continue
        if len(history) >= 40 or len(content) > left:
            break
        history.append({"role": role, "content": content})
        left -= len(content)
    return history[::-1]


_STORE_LABEL = re.compile(r"[0-9a-f]{32}")


def folder_identity(path):
    """The folder's filesystem identity, as the desktop app records it:
    device and inode on Unix, creation time on Windows. Another name for the
    folder shares it; a copy of the folder does not."""
    st = os.stat(os.path.realpath(path))
    if os.name == "nt":
        return f"w:{getattr(st, 'st_birthtime_ns', None) or st.st_ctime_ns}"
    return f"u:{st.st_dev}:{st.st_ino}"


def desktop_store_label(sessions):
    """The desktop app's random label for this conversation folder, or ''.

    The label file (sessions/.desktop-store-id) holds the label and the
    identity of the folder it was made for. It counts only as a plain file in
    that same folder, so a copied folder never reports the original's label.
    Read on every call, so the answer always matches the file.
    """
    path = Path(sessions) / ".desktop-store-id"
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return ""
        lines = path.read_text(encoding="ascii").splitlines()
        label, made_for = lines[0].strip(), lines[1].strip()
        if not _STORE_LABEL.fullmatch(label) or made_for != folder_identity(sessions):
            return ""
    except (OSError, UnicodeDecodeError, IndexError):
        return ""
    return label

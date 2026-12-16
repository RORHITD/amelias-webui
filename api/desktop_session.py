"""Project and carried-history validation for the desktop console."""

from collections import OrderedDict
from pathlib import Path
import re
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


def desktop_store_label(sessions):
    """The desktop app's random label for this conversation folder, or ''.

    Read on every call: the desktop app creates it (sessions/.desktop-store-id)
    and compares it with what this server reports, so two spellings of one
    folder agree and two different folders never do.
    """
    try:
        value = (Path(sessions) / ".desktop-store-id").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    return value if _STORE_LABEL.fullmatch(value) else ""

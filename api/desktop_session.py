"""Project and carried-history validation for the desktop console."""

from pathlib import Path
import re
from uuid import UUID

_PROJECT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")


def project_workspace(slug, create, scope=None):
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
            root.mkdir(parents=True, exist_ok=True)
            target.mkdir()
        except FileExistsError:
            raise ValueError("A project with this name already exists. Open it or choose a different name.") from None
        except OSError:
            raise ValueError("Could not create the project folder. Check the computer's available space and try again.") from None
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

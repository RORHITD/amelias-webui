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


_STORE_LABEL = re.compile(rb"[0-9a-f]{32}")
_LABEL_MAX = 256


def _windows_identity(path):
    """Volume serial and file ID of a Windows folder, exactly as the desktop
    app computes them (amelia_connector::store::folder_identity): FILE_ID_INFO
    when the file system has 128-bit IDs, else the 64-bit file index. Opening
    follows links and junctions, so every name for the folder agrees; a copy
    gets a new ID even when its timestamps were preserved."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value
    # GENERIC_READ, share read/write/delete, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS
    handle = create(str(path), 0x80000000, 0x7, None, 3, 0x02000000, None)
    if handle in (None, invalid):
        raise OSError(ctypes.get_last_error(), "could not open the conversation folder")
    try:
        class FileIdInfo(ctypes.Structure):
            _fields_ = [("volume", ctypes.c_ulonglong), ("file_id", ctypes.c_ubyte * 16)]

        info = FileIdInfo()
        ex = kernel32.GetFileInformationByHandleEx
        ex.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        if ex(handle, 18, ctypes.byref(info), ctypes.sizeof(info)) and any(info.file_id):
            file_id = "".join(f"{b:02x}" for b in reversed(bytes(info.file_id)))
            return f"w:{info.volume:016x}:{file_id}"

        class ByHandle(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("times", wintypes.DWORD * 6),
                        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

        old = ByHandle()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(old)):
            raise OSError(ctypes.get_last_error(), "could not read the conversation folder")
        return f"w:{old.volume:08x}:{(old.index_high << 32) | old.index_low:016x}"
    finally:
        kernel32.CloseHandle(handle)


def folder_identity(path):
    """The folder's filesystem identity, as the desktop app records it:
    device and inode on Unix, volume serial and file ID on Windows. Another
    name for the folder shares it; a copy of the folder does not."""
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        raise NotADirectoryError(real)
    if os.name == "nt":
        return _windows_identity(real)
    st = os.stat(real)
    return f"u:{st.st_dev}:{st.st_ino}"


def parse_store_label(data):
    """(label, made_for) when `data` is exactly `<32 lowercase hex>\\n<identity>\\n`
    in at most 256 ASCII bytes, else None. The desktop app reads the file
    with the same rule (amelia_connector::store::parse_label), so the two can
    never disagree about a damaged file."""
    if not isinstance(data, bytes) or len(data) > _LABEL_MAX or not data.endswith(b"\n"):
        return None
    if any(b > 0x7F for b in data):
        return None
    parts = data[:-1].split(b"\n")
    if len(parts) != 2:
        return None
    label, made_for = parts
    if not _STORE_LABEL.fullmatch(label) or not made_for or not all(0x21 <= b <= 0x7E for b in made_for):
        return None
    return label.decode("ascii"), made_for.decode("ascii")


def desktop_store_label(sessions):
    """The desktop app's random label for this conversation folder, or ''.

    The label file (sessions/.desktop-store-id) holds the label and the
    identity of the folder it was made for. It counts only as a plain file in
    that same folder, so a copied folder never reports the original's label.
    Read on every call, so the answer always matches the file; the app repairs
    a damaged file under its lock and then reads this answer again.
    """
    path = Path(sessions) / ".desktop-store-id"
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return ""
        with open(path, "rb") as handle:
            parsed = parse_store_label(handle.read(_LABEL_MAX + 1))
        if parsed is None or parsed[1] != folder_identity(sessions):
            return ""
    except (OSError, ValueError):
        return ""
    return parsed[0]

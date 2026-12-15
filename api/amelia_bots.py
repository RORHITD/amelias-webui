"""Amelia Bot Teams — the desktop "computer runner" for bots.

Scope, read alongside ``SPEC.md`` §"How a bot runs → Computer runner": the
Amelia server (a separate service, not in this repo) decides a bot should run
on this machine and relays ``POST /api/amelia/bots/run`` to us through the
machine relay (``connect.py`` ``serve_one``, which proxies an authenticated
websocket frame from the paired relay session into a plain loopback HTTP
request — see ``connect.py`` and ``api/auth.py`` ``PUBLIC_PATHS`` for why this
path does not also require a browser session).

This module is the entire computer-runner: it validates the run request,
answers 202 immediately, and does the actual work — an at-most-8-step
tool-calling loop against a LOCAL model only (never a cloud model, regardless
of posture, unless the bot's posture explicitly allows the user's own
locally-configured API key) — on a background thread from a small bounded
pool. Progress and results are POSTed back to ``callback_url`` with the
per-run token; nothing here ever logs that token, and nothing here ever
*executes* a risky action (email, message, public post, spend, delete, run a
command) — those are always reported as ``approval_requests`` for the Amelia
server to evaluate and, if allowed, carry out itself.

State (pause flag, last capacity measurement) is persisted under this
module's own directory beneath ``STATE_DIR`` — see ``api/shares.py`` for the
atomic-write convention this mirrors.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import mimetypes
import os
import posixpath
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from api.config import STATE_DIR
from api.error_reporting import report_error

# ── constants ─────────────────────────────────────────────────────────────

BOTS_DIR = STATE_DIR / "amelia_bots"
_STATE_PATH = BOTS_DIR / "state.json"
_CAPACITY_PATH = BOTS_DIR / "capacity.json"
_STATE_LOCK = threading.RLock()

# Per-run downloaded media (see `fetch_media`) — a subdirectory of this
# module's own existing state directory under STATE_DIR, the same location
# api/media_snapshots.py's content store uses as its sibling convention,
# rather than a brand-new top-level directory.
MEDIA_DIR = BOTS_DIR / "media"

MAX_STEPS = 8
DEFAULT_MAX_PARALLEL = 2
RUN_TIMEOUT_SECONDS = 120.0
CALLBACK_MAX_ATTEMPTS = 4
CALLBACK_BACKOFF_BASE = 0.5

RISKY_ACTIONS = frozenset({
    "send_email", "send_message", "post_public", "spend_money", "delete", "run_command",
})
# Tools the computer runner is trusted to execute directly — never a risky action.
SAFE_TOOLS = frozenset({"read_page", "post_message", "update_task", "remember", "fetch_media"})

READ_PAGE_MAX_BYTES = 200_000
READ_PAGE_TIMEOUT_SECONDS = 10.0

_FAKE_MODEL_ENV = "BOTS_FAKE_MODEL"


def fake_model_enabled() -> bool:
    return str(os.environ.get(_FAKE_MODEL_ENV, "")).strip() in ("1", "true", "yes")


_LOOPBACK_ADDRS = {"127.0.0.1", "::1"}


def is_loopback_client(handler) -> bool:
    """True only when the TCP peer is this machine.

    PUBLIC_PATHS drops the browser-session requirement for these routes (see
    api/auth.py), so this is the entire remaining trust boundary: whoever can
    open a loopback socket to this port. Both legitimate callers already
    satisfy it — connect.py's ``serve_one`` proxies over ``http.client`` to
    ``127.0.0.1`` (see connect.py), and the Tauri tray calls the local server
    directly — so this never has to reject a real caller, only a request that
    somehow arrived from off-machine (e.g. HERMES_WEBUI_HOST overridden to
    bind non-loopback). Fails closed: an address that can't be read is
    treated as non-loopback.
    """
    try:
        addr = handler.client_address[0]
    except Exception:
        return False
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_loopback or addr in _LOOPBACK_ADDRS


# ── persisted state (pause flag + capacity result) ──────────────────────────
#
# Mirrors api/shares.py's tempfile+fsync+os.replace atomic-write pattern.
# Kept as a small local copy rather than a shared import — the repo's existing
# convention (see api/media_snapshots.py) is each module owns its own copy of
# this helper instead of a cross-module dependency for a few lines of I/O.

def _write_json_atomic(path: Path, payload: dict) -> None:
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _load_state() -> dict:
    with _STATE_LOCK:
        return _read_json(_STATE_PATH)


def _save_state(state: dict) -> None:
    with _STATE_LOCK:
        _write_json_atomic(_STATE_PATH, state)


def is_paused() -> bool:
    return bool(_load_state().get("paused", False))


def set_paused(paused: bool) -> None:
    state = _load_state()
    state["paused"] = bool(paused)
    _save_state(state)


def get_chosen_model_override() -> str | None:
    """The person's own pick, when they've set one — read by
    ``choose_model_endpoint`` ahead of the loaded-model/family/size/quant
    heuristic, and reported back by ``GET /api/amelia/bots/status`` as
    ``chosen_model`` so the setting is visible, not just settable."""
    val = _load_state().get("chosen_model_override")
    return val if isinstance(val, str) and val else None


def set_chosen_model_override(model: str | None) -> None:
    state = _load_state()
    if model:
        state["chosen_model_override"] = model
    else:
        state.pop("chosen_model_override", None)
    _save_state(state)


def load_capacity() -> dict | None:
    data = _read_json(_CAPACITY_PATH)
    return data or None


def _save_capacity(result: dict) -> None:
    _write_json_atomic(_CAPACITY_PATH, result)


def configured_max_parallel() -> int:
    """The pool size to use right now: a measured value, else the default."""
    cap = load_capacity()
    if cap and isinstance(cap.get("max_parallel"), int) and cap["max_parallel"] > 0:
        return cap["max_parallel"]
    return DEFAULT_MAX_PARALLEL


# ── bounded worker pool ──────────────────────────────────────────────────────
#
# Self-contained rather than reusing api/background_process.py's session-event
# machinery: that module is coupled to chat-session streaming/SSE state this
# runner has nothing to do with. A dedicated bounded semaphore keeps "max
# parallel bot runs" simple to reason about and simple to unit-test.

class _RunPool:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: dict[str, dict] = {}
        self._queue: list[Callable[[], None]] = []

    def _capacity(self) -> int:
        return max(1, configured_max_parallel())

    def submit(self, run_id: str, fn: Callable[[], None]) -> None:
        with self._lock:
            self._running[run_id] = {"started_at": time.time()}

        def _wrapped():
            try:
                fn()
            finally:
                with self._lock:
                    self._running.pop(run_id, None)
                self._drain()

        with self._lock:
            if len(self._running) - 1 < self._capacity():  # slot already reserved above
                threading.Thread(target=_wrapped, daemon=True, name=f"bot-run-{run_id}").start()
                return
            # Over capacity: release the reservation, queue instead.
            self._running.pop(run_id, None)
            self._queue.append(lambda: self._start(run_id, fn))

    def _start(self, run_id: str, fn: Callable[[], None]) -> None:
        with self._lock:
            self._running[run_id] = {"started_at": time.time()}

        def _wrapped():
            try:
                fn()
            finally:
                with self._lock:
                    self._running.pop(run_id, None)
                self._drain()

        threading.Thread(target=_wrapped, daemon=True, name=f"bot-run-{run_id}").start()

    def _drain(self) -> None:
        with self._lock:
            if not self._queue or len(self._running) >= self._capacity():
                return
            nxt = self._queue.pop(0)
        nxt()

    def status(self) -> dict:
        with self._lock:
            return {"running": len(self._running), "queued": len(self._queue)}


_POOL = _RunPool()


# ── validation ───────────────────────────────────────────────────────────────

class ValidationError(ValueError):
    pass


def _require_str(body: dict, key: str) -> str:
    val = body.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValidationError(f"missing or invalid '{key}'")
    return val


def validate_run_request(body: dict) -> dict:
    """Validate the SPEC body for POST /api/amelia/bots/run.

    Body shape (SPEC.md "Computer runner"):
      {run_id, token, callback_url, bot:{...}, context:[...], prompt, tools,
       model_hint:{posture, model}}
    """
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    run_id = _require_str(body, "run_id")
    token = _require_str(body, "token")
    callback_url = _require_str(body, "callback_url")
    bot = body.get("bot")
    if not isinstance(bot, dict) or not bot.get("id"):
        raise ValidationError("missing or invalid 'bot'")
    prompt = body.get("prompt")
    if prompt is not None and not isinstance(prompt, str):
        raise ValidationError("'prompt' must be a string when present")
    context = body.get("context")
    if context is not None and not isinstance(context, list):
        raise ValidationError("'context' must be a list when present")
    tools = body.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise ValidationError("'tools' must be a list when present")
    model_hint = body.get("model_hint") or {}
    if not isinstance(model_hint, dict):
        raise ValidationError("'model_hint' must be an object when present")

    parsed = urllib.parse.urlsplit(callback_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValidationError("'callback_url' must be an http(s) URL")

    return {
        "run_id": run_id,
        "token": token,
        "callback_url": callback_url,
        "bot": bot,
        "prompt": prompt or "",
        "context": context or [],
        "tools": tools or [],
        "posture": str(model_hint.get("posture") or bot.get("posture") or "balanced"),
        "model": model_hint.get("model") or bot.get("model"),
    }


# ── SSRF-safe read_page ──────────────────────────────────────────────────────
#
# Local copy of the private-network guard, matching api/routes.py's
# `_tts_addr_is_blocked` / `_tts_host_is_blocked_target` / pin-and-resolve
# trio (module-local copies are this repo's existing convention rather than a
# generic shared helper — see api/media_snapshots.py's atomic-write copy).

def _addr_is_blocked(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _resolve_pinned_address(hostname: str, port: int | None) -> str:
    host = (hostname or "").strip().lower()
    if not host:
        raise ValidationError("invalid read_page host")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except Exception as exc:
        raise ValidationError("could not resolve read_page host") from exc
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        pinned = str(sockaddr[0])
        if _addr_is_blocked(pinned):
            raise ValidationError("read_page target is not allowed (private network)")
        return pinned
    raise ValidationError("could not resolve read_page host")


def read_page(url: str) -> dict:
    """Local, size/time-capped fetch. http(s) only; refuses private-network
    addresses (including a hostname that resolves to one, DNS-rebinding
    style)."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValidationError("read_page url must be http(s)")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    # Resolve-and-pin before connecting (TOCTOU-safe, matches the tts helper).
    _resolve_pinned_address(parsed.hostname, port)

    req = urllib.request.Request(url, headers={"User-Agent": "Amelia-Bot-Runner/1.0"})

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    start = time.time()
    with opener.open(req, timeout=READ_PAGE_TIMEOUT_SECONDS) as resp:
        raw = resp.read(READ_PAGE_MAX_BYTES + 1)
        truncated = len(raw) > READ_PAGE_MAX_BYTES
        raw = raw[:READ_PAGE_MAX_BYTES]
        text = raw.decode("utf-8", errors="replace")
    return {
        "url": url,
        "status": getattr(resp, "status", 200),
        "text": text,
        "truncated": truncated,
        "elapsed_ms": int((time.time() - start) * 1000),
    }


# ── fetch_media: download a media file onto THIS machine ────────────────────
#
# Richy asked an agent to download a viral video and hand him the file;
# agents can only produce text today. What a person does with a downloaded
# file is their own responsibility — the capability is ours to provide, but
# only onto the user's OWN computer (their hardware, their tools), never onto
# an Amelia server. This mirrors read_page's SSRF guard (resolve-and-pin,
# refuse loopback/RFC1918/link-local) plus a size cap and a time cap, and
# adds one extra guard read_page doesn't need: a redirect must be
# re-validated at EVERY hop, because a URL that looks public can still 302
# straight to a private address, and the guard must hold for the byte
# source actually fetched — not just the URL first typed in.

MEDIA_FETCH_MAX_BYTES_ENV = "BOTS_MEDIA_MAX_BYTES"
DEFAULT_MEDIA_FETCH_MAX_BYTES = 500 * 1024 * 1024
MEDIA_FETCH_TIMEOUT_ENV = "BOTS_MEDIA_TIMEOUT_SECONDS"
DEFAULT_MEDIA_FETCH_TIMEOUT_SECONDS = 300.0
MEDIA_FETCH_CHUNK_BYTES = 262_144

# Conservative on purpose: these are the content types SPEC calls "direct
# media" (audio/*, video/*, image/*, or application/pdf and similar).
# Anything else is treated as a page URL and handed to the local extractor
# path instead of being downloaded blind.
_DIRECT_MEDIA_CT_PREFIXES = ("audio/", "video/", "image/")
_DIRECT_MEDIA_CT_EXACT = frozenset({"application/pdf"})

_FILENAME_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def media_fetch_max_bytes() -> int:
    raw = os.environ.get(MEDIA_FETCH_MAX_BYTES_ENV, "").strip()
    if not raw:
        return DEFAULT_MEDIA_FETCH_MAX_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MEDIA_FETCH_MAX_BYTES
    return value if value > 0 else DEFAULT_MEDIA_FETCH_MAX_BYTES


def media_fetch_timeout_seconds() -> float:
    raw = os.environ.get(MEDIA_FETCH_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_MEDIA_FETCH_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MEDIA_FETCH_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_MEDIA_FETCH_TIMEOUT_SECONDS


def _looks_like_direct_media_content_type(content_type: str) -> bool:
    ct = (content_type or "").strip().lower()
    if not ct:
        return False
    return ct.startswith(_DIRECT_MEDIA_CT_PREFIXES) or ct in _DIRECT_MEDIA_CT_EXACT


def _safe_media_dirname(name: str) -> str:
    cleaned = _FILENAME_SANITIZE_RE.sub("_", str(name or "")).strip("._")
    return (cleaned or "run")[:100]


def _safe_media_filename(filename: str | None, url: str, content_type: str) -> str:
    candidate = os.path.basename(str(filename or "").strip())
    if not candidate:
        parsed = urllib.parse.urlsplit(url)
        candidate = posixpath.basename(urllib.parse.unquote(parsed.path))
    candidate = _FILENAME_SANITIZE_RE.sub("_", candidate).strip("._")
    if not candidate:
        candidate = "media"
    if "." not in candidate:
        ext = mimetypes.guess_extension((content_type or "").split(";")[0].strip())
        if ext:
            candidate += ext
    return candidate[:200]


def _safe_media_stem(filename: str | None) -> str | None:
    if not filename:
        return None
    stem = os.path.basename(str(filename)).rsplit(".", 1)[0]
    stem = _FILENAME_SANITIZE_RE.sub("_", stem).strip("._")
    return stem or None


class _MediaRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows same-scheme http(s) redirects only, re-running the SSRF guard
    against each hop's target before following it. Without this, a
    public-looking URL could 302 straight to a private address and the
    initial-URL check alone would never see it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValidationError(f"fetch_media refuses a redirect to a non-http(s) target: {newurl}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        _resolve_pinned_address(parsed.hostname, port)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_media_url(url: str, timeout: float):
    """SSRF-guarded open of *url*, following only re-validated same-scheme
    redirects. Returns the open response (caller must close it)."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValidationError("fetch_media url must be http(s)")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    _resolve_pinned_address(parsed.hostname, port)

    req = urllib.request.Request(url, headers={"User-Agent": "Amelia-Bot-Runner/1.0"})
    opener = urllib.request.build_opener(_MediaRedirectHandler)
    try:
        return opener.open(req, timeout=timeout)
    except ValidationError:
        raise
    except (TimeoutError, socket.timeout) as exc:
        raise ValidationError(
            f"fetch_media timed out after {timeout:g}s connecting to {url} — "
            f"set {MEDIA_FETCH_TIMEOUT_ENV} to raise the time cap"
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise ValidationError(
                f"fetch_media timed out after {timeout:g}s connecting to {url} — "
                f"set {MEDIA_FETCH_TIMEOUT_ENV} to raise the time cap"
            ) from exc
        raise ValidationError(f"fetch_media could not reach {url}: {exc.reason}") from exc


def _stream_response_to_file(resp, dest_path: Path, *, max_bytes: int, deadline: float) -> int:
    """Stream *resp* to *dest_path*, enforcing the size cap on ACTUAL bytes
    seen (never trusting a declared Content-Length alone) and an overall
    wall-clock deadline (catches a slow trickle whose individual reads never
    themselves block long enough to trip the socket timeout). tmp+rename so
    a cap violation or crash never leaves a partial file at the final name."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f".{dest_path.name}.part"
    written = 0
    try:
        with open(tmp_path, "wb") as f:
            while True:
                if time.time() > deadline:
                    raise ValidationError(
                        "fetch_media exceeded its time cap while downloading — "
                        f"set {MEDIA_FETCH_TIMEOUT_ENV} to raise it"
                    )
                chunk = resp.read(MEDIA_FETCH_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ValidationError(
                        f"file exceeded the {max_bytes // (1024 * 1024)}MB size cap mid-download — "
                        f"set {MEDIA_FETCH_MAX_BYTES_ENV} to raise it"
                    )
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, dest_path)
    except BaseException:
        for p in (tmp_path, dest_path):
            try:
                p.unlink()
            except OSError:
                pass
        raise
    return written


def fetch_media(url: str, *, filename: str | None = None, run_id: str) -> dict:
    """The fetch_media tool: download *url* onto THIS machine, into a
    per-run folder under MEDIA_DIR, and return
    ``{path, filename, bytes, mime, duration?}``.

    Direct media (an audio/*, video/*, image/*, or application/pdf
    Content-Type) is streamed straight through the SSRF-guarded fetch above.
    Anything else is treated as a page URL and handed to a local ``yt-dlp``
    install if one is on PATH; if there isn't one, the failure names exactly
    what's missing and how to install it — never a vague failure, and this
    never installs it automatically.

    Every failure mode (paused, SSRF refusal, size cap, time cap, missing or
    failing extractor) raises ValidationError with one clear, human-readable
    reason the caller can relay to the person as-is.
    """
    if is_paused():
        raise ValidationError("fetch_media is not allowed while the bot runner is paused")
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("fetch_media requires a 'url'")

    max_bytes = media_fetch_max_bytes()
    timeout = media_fetch_timeout_seconds()
    deadline = time.time() + timeout
    run_dir = MEDIA_DIR / _safe_media_dirname(run_id)

    resp = _open_media_url(url, timeout)
    try:
        content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if _looks_like_direct_media_content_type(content_type):
            declared_len_raw = resp.headers.get("Content-Length")
            declared_len = None
            if declared_len_raw is not None:
                try:
                    declared_len = int(declared_len_raw)
                except (TypeError, ValueError):
                    declared_len = None
            # A separate `if`, not an `except` branch above: ValidationError
            # IS-A ValueError, so raising it from inside that try/except
            # would be caught right back by the same `except ValueError`.
            if declared_len is not None and declared_len > max_bytes:
                raise ValidationError(
                    f"file is larger than the {max_bytes // (1024 * 1024)}MB size cap "
                    f"(server reports {declared_len} bytes) — "
                    f"set {MEDIA_FETCH_MAX_BYTES_ENV} to raise it"
                )
            dest_name = _safe_media_filename(filename, url, content_type)
            dest_path = run_dir / dest_name
            written = _stream_response_to_file(resp, dest_path, max_bytes=max_bytes, deadline=deadline)
            return {
                "path": str(dest_path),
                "filename": dest_name,
                "bytes": written,
                "mime": content_type or "application/octet-stream",
            }
    finally:
        resp.close()

    # Not a direct-media Content-Type: this is a page, not a file — extract
    # with a local yt-dlp install if there is one. (Imported lazily, and
    # from a dedicated module — see api/amelia_media_extractor.py's
    # docstring for why the one legitimate subprocess call in this feature
    # lives outside api/amelia_bots.py.)
    from api.amelia_media_extractor import ExtractorError, extract_media, extractor_available

    if not extractor_available():
        raise ValidationError(
            "this looks like a page, not a direct media file, and fetching it needs a local "
            "video/audio extractor (yt-dlp) that isn't installed on this machine. Install it "
            "yourself — e.g. `brew install yt-dlp` or `pip install yt-dlp` — then try again. "
            "This tool never installs anything for you."
        )
    try:
        result = extract_media(
            url, run_dir, filename_stem=_safe_media_stem(filename),
            timeout=max(0.0, deadline - time.time()),
        )
    except ExtractorError as exc:
        raise ValidationError(str(exc)) from exc
    if result["bytes"] > max_bytes:
        try:
            Path(result["path"]).unlink()
        except OSError:
            pass
        raise ValidationError(
            f"downloaded file was {result['bytes']} bytes, over the "
            f"{max_bytes // (1024 * 1024)}MB size cap — "
            f"set {MEDIA_FETCH_MAX_BYTES_ENV} to raise it"
        )
    return result


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# ── local model discovery ────────────────────────────────────────────────────
#
# Uniform OpenAI-compatible surface (/v1/models, /v1/chat/completions) —
# Ollama, LM Studio, and mlx_lm.server all speak it, so one client covers all
# three rather than three bespoke wire formats.

_LOCAL_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("ollama", "http://127.0.0.1:11434"),
    ("lmstudio", "http://127.0.0.1:1234"),
    ("mlx", "http://127.0.0.1:8080"),
    # Jan's local API server. Same list as the desktop connector
    # (amelias-agent-ios desktop/crates/amelia-connector/src/runtimes.rs), so
    # "the models on this computer" means the same thing to both.
    ("jan", "http://127.0.0.1:1337"),
)


def _ollama_host_base() -> str | None:
    """OLLAMA_HOST, the variable Ollama itself reads, when it names THIS
    computer — as an origin ("http://127.0.0.1:11500"). None when unset or
    pointing anywhere else: a remote Ollama is somebody else's machine, and a
    model on it is not free and not local.

    Parsed and rebuilt from host and port, never passed through: a string
    that merely looks like loopback ("http:@evil.example/://127.0.0.1") must
    not be sent anywhere."""
    raw = (os.environ.get("OLLAMA_HOST") or "").strip()
    if not raw:
        return None
    from urllib.parse import urlsplit

    has_scheme = "://" in raw
    try:
        u = urlsplit(raw if has_scheme else f"http://{raw}")
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or u.username or u.password:
        return None
    host = (u.hostname or "").lower()
    if host in ("0.0.0.0", "127.0.0.1"):
        host = "127.0.0.1"
    elif host == "localhost":
        host = "localhost"
    elif host == "::1":
        host = "[::1]"
    else:
        return None
    if port is None:
        # "host" alone means Ollama's port; a URL with a scheme and no port
        # means that scheme's port, the way any URL is read.
        port = 11434 if not has_scheme else (443 if u.scheme == "https" else 80)
    return f"{u.scheme}://{host}:{port}"


def _local_candidates() -> tuple[tuple[str, str], ...]:
    base = _ollama_host_base()
    if not base:
        return _LOCAL_CANDIDATES
    return tuple((pid, base if pid == "ollama" else url) for pid, url in _LOCAL_CANDIDATES)


def runs_elsewhere(model_id: str, entry: dict | None = None) -> bool:
    """True for a model a local server only RELAYS to somewhere else: Ollama's
    cloud models (named "...:cloud" / "...-cloud", with remote_host or
    remote_model set) and Jan's remote engines (engine "openai", "anthropic",
    ...). Running one sends the person's words off this computer, so it is
    never offered or picked as a local model. Same rule as the desktop
    connector's runs_elsewhere()."""
    name = str(model_id or "").strip().lower()
    tag = name.rsplit(":", 1)[-1]
    if tag == "cloud" or tag.endswith("-cloud") or name.endswith("-cloud"):
        return True
    entry = entry if isinstance(entry, dict) else {}
    for key in ("remote_host", "remote_model"):
        if str(entry.get(key) or "").strip():
            return True
    engine = str(entry.get("engine") or "").strip().lower()
    if engine and engine not in {
        "llama-cpp", "llamacpp", "llama.cpp", "cortex", "cortex.llamacpp",
        "nitro", "mlx", "onnx", "tensorrt-llm",
    }:
        return True
    return False


def _configured_base_url(provider_id: str) -> str | None:
    try:
        from api.config import _get_provider_base_url
        return _get_provider_base_url(provider_id)
    except Exception:
        return None


class _NoRuntimeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_local_model_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRuntimeRedirect())


def _probe_openai_compat(base_url: str, timeout: float = 2.5) -> list[str] | None:
    """Return the model id list if base_url answers GET /v1/models, else None."""
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/v1/models")
        opener = _local_model_opener.open if os.environ.get("AMELIA_DESKTOP") == "1" else urllib.request.urlopen
        with opener(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        ids = [
            m.get("id") for m in (data.get("data") or [])
            if isinstance(m, dict) and m.get("id") and not runs_elsewhere(m.get("id"), m)
        ]
        return ids
    except Exception:
        return None


def discover_local_models() -> list[dict]:
    """Return every reachable local OpenAI-compatible server, each as
    {provider, base_url, models:[...]}. Read-only: never starts or stops a
    local model server.

    Unfiltered on purpose — this is also what status_snapshot() reports as
    ``local_models`` for transparency, so it should show everything actually
    installed. A model on the user's own computer is never restricted from
    *availability* by name. Excluded here: models a local server only relays
    to the cloud (``runs_elsewhere``) — they are not on this computer.
    Models that cannot chat at all (embedding-only, vision-only) are listed
    but never selected (``cannot_chat``). Preferring a mainstream
    model for the automatic default lives in ``select_model`` /
    ``choose_model_endpoint`` below, applied at the point a model is chosen
    to run something, not at discovery time.
    """
    found: list[dict] = []
    seen_urls: set[str] = set()
    from api.local_runtimes import _is_loopback

    desktop = os.environ.get("AMELIA_DESKTOP") == "1"
    for provider_id, default_base in _local_candidates():
        base = _configured_base_url(provider_id) or default_base
        if desktop:
            if not _is_loopback(base):
                continue
            base = base.rstrip("/").removesuffix("/v1")
        if base in seen_urls:
            continue
        models = _probe_openai_compat(base)
        if models is not None:
            seen_urls.add(base)
            found.append({"provider": provider_id, "base_url": base, "models": models})
    return found


def _ollama_loaded_models(base_url: str, timeout: float = 2.5) -> set[str]:
    """Model names currently loaded in memory, per Ollama's native GET
    /api/ps (no OpenAI-compatible equivalent exists for this). Read-only —
    never loads or unloads anything. Returns an empty set for any failure or
    for a non-Ollama base_url (nothing to ask)."""
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/api/ps")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        return {
            m.get("name") or m.get("model")
            for m in (data.get("models") or [])
            if isinstance(m, dict) and (m.get("name") or m.get("model"))
        }
    except Exception:
        return set()


# ── model selection policy ───────────────────────────────────────────────────
#
# Policy change from the product owner: models on the user's own computer are
# never restricted from *availability* — the abliterated/uncensored/roleplay
# ban that origin/main commit 375dc8a described ("uncensored and role-play
# fine-tunes are neither listed nor runnable") applied to models served
# through Amelia's own OpenRouter key (the backend), not to local models the
# user runs themselves. Here, that name pattern is only a PREFERENCE used to
# pick the automatic default when nothing else decides (no override, nothing
# loaded) — see ``is_deprioritized_default``. An explicit override, or a
# local server whose only chat-capable models match the pattern, still uses
# them; see ``select_model`` / ``choose_model_endpoint``.
#
# Embedding-only and vision-only models are a different, capability-based
# check (``cannot_chat``) — those are skipped everywhere, including an
# override, because they cannot do the job at all, not because of a
# preference.

_DEPRIORITIZED_DEFAULT_RE = re.compile(
    r"abliterat|uncensor|heretic|nsfw|roleplay|role-play|rp-", re.IGNORECASE
)
_CANNOT_CHAT_RE = re.compile(r"embed|-vl", re.IGNORECASE)

# Known general-instruct model families, ranked by preference when nothing
# else (loaded state, an explicit override) decides it. Order is a judgment
# call, not a claim about quality — it only needs to be deterministic.
_KNOWN_FAMILIES = ("qwen", "gpt-oss", "gemma", "llama", "glm", "deepseek", "mistral")

_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)b(?![a-z0-9])", re.IGNORECASE)
_QUANT_RE = re.compile(r"q(\d)(?:_[a-z0-9]+)?", re.IGNORECASE)
_MID_SIZE_TARGET_B = 30.0  # "a mid-size quant" — not the biggest, not the smallest
_MID_QUANT_TARGET_BITS = 5  # q4/q5 balance speed and quality; q2 degrades, q8 is slow


def is_deprioritized_default(name: str) -> bool:
    """True when *name* should be passed over for the AUTOMATIC default pick
    (no override given, nothing else decides) in favor of a mainstream
    instruct model — never a restriction on availability. An explicit
    override, or a local server where every chat-capable model matches this,
    still selects one of these — see ``select_model``.

    Pure and name-based only — it never makes a network call — so it is
    cheap enough to call on every candidate and easy to unit-test against
    the exact list of preference-deprioritized name patterns.
    """
    if not name:
        return False
    return bool(_DEPRIORITIZED_DEFAULT_RE.search(name))


def cannot_chat(name: str) -> bool:
    """True when *name* cannot serve as a chat model at all — embedding-only
    or vision-only — a capability fact, not a preference. Skipped
    everywhere, including against an explicit override, because it simply
    cannot do the job."""
    if not name:
        return True
    if os.environ.get("AMELIA_DESKTOP") == "1":
        return "embed" in name.lower() or "rerank" in name.lower()
    return bool(_CANNOT_CHAT_RE.search(name))


def _model_family(name: str) -> str | None:
    lname = name.lower()
    for fam in _KNOWN_FAMILIES:
        if fam in lname:
            return fam
    return None


def _model_size_b(name: str) -> float | None:
    m = _SIZE_RE.search(name)
    return float(m.group(1)) if m else None


def _model_quant_bits(name: str) -> int | None:
    m = _QUANT_RE.search(name)
    return int(m.group(1)) if m else None


def select_model(models: list[str], *, loaded: set[str] | None = None, override: str | None = None) -> str | None:
    """Pure, deterministic pick from *models*. Returns ``None`` only when
    every candidate ``cannot_chat`` (embedding-only/vision-only) — never
    merely because of a name-based preference; the caller turns a ``None``
    into the ``no_local_model`` path with a friendly message — see
    ``choose_model_endpoint``.

    Order of preference:
      1. ``override``, if it names a chat-capable model that's present —
         honored even when the override is a deprioritized-by-default model
         (e.g. an abliterated one): the user's own local machine, the
         user's own explicit pick.
      2. A model that's already loaded (``loaded``, from ``GET /api/ps``) —
         free to use right now, no cold-load latency.
      3. The best-scoring general-instruct model, preferring one NOT
         deprioritized-by-default (``is_deprioritized_default``) when one is
         available; if every chat-capable candidate is deprioritized, the
         best of THOSE is used rather than failing. Scoring: known family
         first, then closest to a mid-size parameter count, then closest to
         a mid quantization — every tiebreak resolved by name so the result
         is reproducible given the same model list.
    """
    candidates = [m for m in models if m and not cannot_chat(m)]
    if not candidates:
        return None
    if override and override in candidates:
        return override

    if os.environ.get("AMELIA_DESKTOP") == "1":
        candidates = [
            model for model in candidates
            if "dolphin3" not in model.lower() and not is_deprioritized_default(model)
        ]
        if not candidates:
            return None

    def score(name: str) -> tuple:
        fam = _model_family(name)
        fam_rank = _KNOWN_FAMILIES.index(fam) if fam else len(_KNOWN_FAMILIES)
        size = _model_size_b(name)
        size_penalty = abs(size - _MID_SIZE_TARGET_B) if size is not None else 9999.0
        quant = _model_quant_bits(name)
        quant_penalty = abs(quant - _MID_QUANT_TARGET_BITS) if quant is not None else 2
        return (fam_rank, size_penalty, quant_penalty, name)

    preferred = [m for m in candidates if not is_deprioritized_default(m)]
    # Never fail merely because every chat-capable model's name is
    # deprioritized-by-default — fall back to the deprioritized pool instead
    # of returning None.
    pool_source = preferred or candidates
    pool = [m for m in pool_source if m in (loaded or ())] or pool_source

    return sorted(pool, key=score)[0]


_OWN_KEY_DEFAULTS = (
    ("openai", "https://api.openai.com", "gpt-5.4-mini"),
    ("anthropic", "https://api.anthropic.com", "claude-haiku-3.5"),
)


def _own_api_key() -> dict | None:
    """A user-configured cloud API key usable locally, when posture allows it.

    Checked only for non-private postures, and only as a fallback when no
    local model is reachable — private posture never reaches this function
    (see choose_model_endpoint). Reuses api/providers.py's own credential
    lookup (env var, .env, credential pool, config.yaml — see
    ``_get_provider_api_key``) rather than re-deriving it here, so a key the
    user already configured through onboarding/settings is recognized the
    same way the rest of the app recognizes it.
    """
    try:
        from api.providers import provider_has_usable_credential, _get_provider_api_key
    except Exception:
        return None
    for provider_id, base_url, default_model in _OWN_KEY_DEFAULTS:
        try:
            if not provider_has_usable_credential(provider_id):
                continue
            key = _get_provider_api_key(provider_id)
        except Exception:
            continue
        if key:
            base = _configured_base_url(provider_id) or base_url
            return {"provider": provider_id, "base_url": base, "api_key": key, "model": default_model}
    return None


class NoLocalModelError(RuntimeError):
    pass


def choose_model_endpoint(posture: str, model_hint: str | None) -> dict:
    """Pick where bot-step model calls go: {provider, base_url, model, api_key?}.

    Private posture = local model only, ever. Every other posture prefers a
    local model too (it's free), and only falls back to the user's own
    configured key when no local model is reachable.

    Model choice within a reachable local server never restricts
    *availability* by name — an abliterated/uncensored/roleplay model is a
    fully usable local model; it is only deprioritized for the AUTOMATIC
    default (``is_deprioritized_default``, applied inside ``select_model``)
    and still wins on an explicit override or when it's the only chat-
    capable model around. The one real capability exclusion is
    ``cannot_chat`` (embedding-only/vision-only models). A server that is
    reachable but has ONLY such models is treated the same as no local
    model at all: private posture stays local-only and gets
    ``no_local_model``; every other posture still tries the user's own key.
    """
    override = model_hint or get_chosen_model_override()
    if os.environ.get("AMELIA_DESKTOP") == "1":
        from api.local_runtimes import best_pick, detect, resolve_desktop_route

        found = detect()
        if override:
            route = resolve_desktop_route(override, found=found)
            if route:
                name, runtime, base = route
                return {"provider": runtime.removeprefix("custom:"), "base_url": base.removesuffix("/v1"),
                        "model": name, "api_key": None}
        else:
            chosen = best_pick(found)
            if chosen:
                runtime, name = chosen
                return {"provider": runtime["provider"], "base_url": runtime["base_url"].removesuffix("/v1"),
                        "model": name, "api_key": None}
        raise NoLocalModelError("Choose an installed chat model or download a recommended model on this computer.")

    local = discover_local_models()
    saw_only_cannot_chat = False
    for provider_entry in local:
        candidates = provider_entry["models"]
        if candidates and all(cannot_chat(m) for m in candidates):
            saw_only_cannot_chat = True
            continue
        loaded = _ollama_loaded_models(provider_entry["base_url"]) if provider_entry["provider"] == "ollama" else set()
        model = select_model(candidates, loaded=loaded, override=override)
        if model:
            return {"provider": provider_entry["provider"], "base_url": provider_entry["base_url"], "model": model, "api_key": None}

    if saw_only_cannot_chat and posture == "private":
        raise NoLocalModelError(
            "only embedding/vision-only local models are available (they cannot chat) — "
            "pull a general-purpose chat model to use Private mode"
        )

    if posture == "private":
        raise NoLocalModelError("no local model reachable and posture is private")

    own_key = _own_api_key()
    if own_key:
        return {
            "provider": own_key["provider"],
            "base_url": own_key["base_url"],
            "model": model_hint or own_key["model"],
            "api_key": own_key["api_key"],
        }
    if saw_only_cannot_chat:
        raise NoLocalModelError(
            "only embedding/vision-only local models are available (they cannot chat), "
            "and no local API key is configured"
        )
    raise NoLocalModelError("no local model reachable and no local API key configured")


# ── the fake model (BOTS_FAKE_MODEL=1) ───────────────────────────────────────
#
# Deterministic, no network, $0 — mirrors SPEC.md "Fake model for tests":
# a scripted reply can contain a tool call. `[[email:a@b.com]]` in the prompt
# makes the fake model call send_email; `[[mention:Writer]]` makes it post a
# message mentioning Writer; `[[fetch_media:<url>|<filename>]]` (filename
# optional) makes it call fetch_media.

_EMAIL_TRIGGER = re.compile(r"\[\[email:([^\]]+)\]\]")
_MENTION_TRIGGER = re.compile(r"\[\[mention:([^\]]+)\]\]")
_FETCH_MEDIA_TRIGGER = re.compile(r"\[\[fetch_media:([^\]|]+)(?:\|([^\]]+))?\]\]")


def _fake_model_step(prompt: str, step: int, origin: str) -> dict:
    """Return {tool, args, done} for one fake-model step, scripted from the
    prompt's trigger markers so tests can exercise approvals and handoffs
    deterministically."""
    m = _EMAIL_TRIGGER.search(prompt)
    if m:
        return {
            "tool": "send_email",
            "args": {"to": m.group(1), "subject": "Fake model test email", "body": prompt},
            "origin": origin,
            "done": True,
        }
    m = _MENTION_TRIGGER.search(prompt)
    if m:
        return {
            "tool": "post_message",
            "args": {"text": f"@{m.group(1)} — fake model handoff"},
            "origin": "user",
            "done": True,
        }
    m = _FETCH_MEDIA_TRIGGER.search(prompt)
    if m:
        args = {"url": m.group(1)}
        if m.group(2):
            args["filename"] = m.group(2)
        return {"tool": "fetch_media", "args": args, "origin": origin, "done": True}
    return {
        "tool": "post_message",
        "args": {"text": f"(fake model) step {step}: {prompt[:120]}"},
        "origin": "user",
        "done": True,
    }


def _call_local_model(endpoint: dict, messages: list[dict], timeout: float = 30.0) -> str:
    """One non-streaming OpenAI-compatible chat completion call."""
    url = endpoint["base_url"].rstrip("/") + "/v1/chat/completions"
    payload = {"model": endpoint["model"], "messages": messages, "stream": False}
    headers = {"Content-Type": "application/json"}
    if endpoint.get("api_key"):
        headers["Authorization"] = f"Bearer {endpoint['api_key']}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    choices = data.get("choices") or []
    if not choices:
        return ""
    return ((choices[0].get("message") or {}).get("content")) or ""


# ── timed generation for capacity measurement ────────────────────────────────
#
# Deliberately NOT `_call_local_model`: that helper waits for the whole
# response and returns only text, so its timing includes a cold model load
# on the very first call and cannot separate "time to first token" from
# "time to the last one" at all — which is exactly how the first real
# capacity run on this box misattributed a cold Ollama load to a 35B model's
# steady-state TTFT. These stream, and the caller is required to warm the
# model (`_warm_model`) before ever calling them for a timed sample.

def _ollama_chat_timed(base_url: str, model: str, prompt: str, *, warm: bool, timeout: float = 60.0) -> dict:
    """One call to Ollama's NATIVE /api/chat (not the OpenAI-compat surface):
    only the native endpoint reports `eval_count`/`eval_duration`, the exact
    tokens-generated / decode-time pair needed for a real tok/s, and only it
    accepts `think` to turn off a reasoning model's hidden thinking tokens
    (which would otherwise inflate both TTFT and the token count).

    ``warm=True`` makes one minimal, untimed, non-streaming call and returns
    as soon as the server answers — enough to force a cold model into memory
    without caring about its content. ``warm=False`` streams and returns
    ``{ttft_s, tok_s}``, with ``tok_s`` computed from eval_count/eval_duration
    when Ollama reports them and ``None`` when it doesn't (the caller falls
    back to a chunk-count estimate in that case).
    """
    payload: dict = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "think": False,
        "options": {"num_predict": 1 if warm else 64},
    }
    if warm:
        payload["stream"] = False
        req = urllib.request.Request(
            base_url.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()  # only the load matters; content is discarded
        return {"ttft_s": None, "tok_s": None}

    payload["stream"] = True
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    start = time.time()
    ttft = None
    eval_count = None
    eval_duration_ns = None
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw_line in resp:
            line = raw_line.strip()
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except ValueError:
                continue
            msg = chunk.get("message") or {}
            # Either a content delta or a reasoning/"thinking" delta counts —
            # `think: False` above should suppress thinking tokens on models
            # that honor it, but a model that ignores the flag must not then
            # report an artificially early TTFT from content that never
            # actually starts until the hidden reasoning finishes.
            if ttft is None and (msg.get("content") or msg.get("thinking") or msg.get("reasoning")):
                ttft = time.time() - start
            if chunk.get("done"):
                eval_count = chunk.get("eval_count")
                eval_duration_ns = chunk.get("eval_duration")
                break
    tok_s = None
    if eval_count and eval_duration_ns:
        tok_s = eval_count / (eval_duration_ns / 1e9)
    return {"ttft_s": ttft if ttft is not None else max(time.time() - start, 1e-6), "tok_s": tok_s}


def _openai_stream_timed(endpoint: dict, timeout: float = 30.0) -> tuple[float, float]:
    """Fallback for a local server that only speaks the OpenAI-compatible
    surface (LM Studio, mlx_lm.server): no `eval_count`/`eval_duration`
    equivalent is exposed generically, so tok/s is estimated from streamed
    chunk count over decode time — SPEC's documented fallback — rather than
    the whole-response/whole-elapsed-time estimate this replaces."""
    url = endpoint["base_url"].rstrip("/") + "/v1/chat/completions"
    payload = {
        "model": endpoint["model"],
        "messages": [{"role": "user", "content": "Reply with one short word."}],
        "stream": True,
        "max_tokens": 64,
        # Ignored by servers that don't recognize it — harmless either way —
        # and turns off visible reasoning on the ones that do.
        "reasoning_effort": "low",
    }
    headers = {"Content-Type": "application/json"}
    if endpoint.get("api_key"):
        headers["Authorization"] = f"Bearer {endpoint['api_key']}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    start = time.time()
    ttft = None
    chunks = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            delta = ((obj.get("choices") or [{}])[0].get("delta") or {})
            if delta.get("content"):
                if ttft is None:
                    ttft = time.time() - start
                chunks += 1
    elapsed = max(time.time() - start, 1e-6)
    tok_s = (chunks / elapsed) if chunks else 0.0
    return (ttft if ttft is not None else elapsed), tok_s


def _warm_model(endpoint: dict | None) -> None:
    """Block until the model is loaded, untimed — called exactly ONCE before
    any timed sample in `measure_capacity`. Without this, the very first
    timed call anywhere pays for the cold load (which can be many seconds
    for a large model) and that cost lands entirely on whichever concurrency
    level happens to run first, which is how a 35B model read as 3.1 tok/s
    at n=1 on hardware capable of far more."""
    if fake_model_enabled():
        delay = float(os.environ.get("BOTS_FAKE_MODEL_WARMUP_MS", "200")) / 1000.0
        time.sleep(delay)
        return
    if endpoint is None:
        return
    if endpoint["provider"] == "ollama":
        _ollama_chat_timed(endpoint["base_url"], endpoint["model"], "Hi", warm=True, timeout=180.0)
        return
    try:
        _call_local_model(endpoint, [{"role": "user", "content": "Hi"}], timeout=180.0)
    except Exception:
        pass  # best-effort — a warm-up failure surfaces properly on the first timed call instead


def _timed_generation(endpoint: dict | None, n: int, levels: tuple[int, ...]) -> tuple[float, float]:
    """One timed short generation. Returns (ttft_seconds, tokens_per_second).

    Under BOTS_FAKE_MODEL, a small deterministic degradation with `n` keeps
    the capacity-selection tests meaningful (see
    test_measure_capacity_degrades_selection_when_latency_exceeds_budget)
    without a real model in the loop.
    """
    if fake_model_enabled():
        delay = float(os.environ.get("BOTS_FAKE_MODEL_LATENCY_MS", "50")) / 1000.0
        delay *= 1.0 + 0.15 * (n / max(levels))
        start = time.time()
        time.sleep(delay)
        return time.time() - start, 32.0

    if endpoint is None:
        raise NoLocalModelError("no local model reachable")
    if endpoint["provider"] == "ollama":
        r = _ollama_chat_timed(
            endpoint["base_url"], endpoint["model"], "Reply with one short word.", warm=False, timeout=60.0
        )
        return r["ttft_s"], (r["tok_s"] if r["tok_s"] else 0.0)
    return _openai_stream_timed(endpoint)


# ── crash reporting for the runner loop ──────────────────────────────────────
#
# Bot runs execute unattended on a background thread — a failure here has no
# person watching it happen the way a chat session does; the only trace used
# to be a short system line in the run's own transcript (see run_bot_steps
# and start_run below). NoLocalModelError (no local model reachable) and
# ValidationError (a tool call refused for an expected, user-facing reason —
# an SSRF-blocked host, a size cap, a bad URL, "paused") are both product
# events, not bugs — see api/error_reporting.py's own docstring for why they
# must never be reported, and RULES in the task that added this: an agent
# declining, a denied approval, a budget limit, or a cancellation is not an
# exception. Everything else that escapes a tool call's own handling is a
# real failure worth seeing.

def _report_bot_error(where: str, exc: BaseException, req: dict, **extra) -> None:
    if isinstance(exc, (ValidationError, NoLocalModelError)):
        return
    tags = {
        "feature": "agents",
        "runner": "computer",
        "bot_id": (req.get("bot") or {}).get("id"),
        "run_id": req.get("run_id"),
        "posture": req.get("posture"),
        "model": req.get("model"),
    }
    tags.update({k: v for k, v in extra.items() if v is not None})
    report_error(where, exc, tags)


# ── the tool-calling loop ────────────────────────────────────────────────────

def run_bot_steps(req: dict, emit) -> None:
    """Run at most MAX_STEPS steps for one bot run, calling emit(kind, **kw)
    for every event, approval_request, and task update. Never executes a
    risky action — those are always emitted as approval_requests."""
    run_id = req["run_id"]
    prompt = req["prompt"] or "Say hello."
    posture = req["posture"]

    try:
        endpoint = None if fake_model_enabled() else choose_model_endpoint(posture, req.get("model"))
    except NoLocalModelError:
        emit("event", kind="status", body="no local model available", data={"bot_id": req["bot"].get("id"), "state": "idle"})
        emit("done", done=True, error="no_local_model")
        return

    emit("event", kind="status", body="working", data={"bot_id": req["bot"].get("id"), "state": "working"})

    context_had_content = any(
        isinstance(ev, dict) and ev.get("kind") in ("message", "result") and ev.get("author", {}).get("type") != "user"
        for ev in (req.get("context") or [])
    )
    origin = "content" if context_had_content else "user"

    for step in range(1, MAX_STEPS + 1):
        if fake_model_enabled():
            decision = _fake_model_step(prompt, step, origin)
        else:
            try:
                reply = _call_local_model(endpoint, [{"role": "user", "content": prompt}])
            except Exception as exc:
                _report_bot_error(
                    "bots:model_call", exc, req,
                    provider=(endpoint or {}).get("provider"), step=str(step),
                )
                emit("event", kind="system", body=f"model call failed: {exc}", data={})
                break
            decision = {"tool": "post_message", "args": {"text": reply}, "origin": origin, "done": True}

        tool = decision["tool"]
        args = decision["args"]
        step_origin = decision.get("origin", origin)

        if tool in RISKY_ACTIONS:
            emit(
                "approval_request",
                action=tool,
                summary=_summarize(tool, args),
                payload=args,
                origin=step_origin,
            )
        elif tool == "post_message":
            emit("event", kind="message", body=args.get("text", ""), data={})
        elif tool == "update_task":
            emit("task", title=args.get("title", ""), status=args.get("status", "todo"))
        elif tool == "remember":
            emit("event", kind="system", body=f"remembered: {args.get('note', '')}", data={})
        elif tool == "read_page":
            try:
                page = read_page(args.get("url", ""))
                emit("event", kind="system", body=f"read {page['url']} ({len(page['text'])} chars)", data={})
            except Exception as exc:
                _report_bot_error("bots:tool:read_page", exc, req, tool="read_page", step=str(step))
                emit("event", kind="system", body=f"read_page failed: {exc}", data={})
        elif tool == "fetch_media":
            try:
                media = fetch_media(args.get("url", ""), filename=args.get("filename"), run_id=run_id)
            except Exception as exc:
                _report_bot_error("bots:tool:fetch_media", exc, req, tool="fetch_media", step=str(step))
                emit("event", kind="system", body=f"fetch_media failed: {exc}", data={})
            else:
                try:
                    sha256 = _sha256_file(media["path"])
                except OSError:
                    sha256 = ""
                emit(
                    "event", kind="system",
                    body=f"fetched {media['filename']} ({media['bytes']} bytes)", data={},
                )
                emit(
                    "attachment",
                    filename=media["filename"], bytes=media["bytes"],
                    mime=media["mime"], sha256=sha256, path=media["path"],
                )
        else:
            emit("event", kind="system", body=f"unknown tool '{tool}' ignored", data={})

        if decision.get("done"):
            break

    emit("event", kind="status", body="idle", data={"bot_id": req["bot"].get("id"), "state": "idle"})
    emit("done", done=True)


def _summarize(action: str, args: dict) -> str:
    if action == "send_email":
        return f"Send an email to {args.get('to', '?')}: {args.get('subject', '')}"
    if action == "send_message":
        return f"Send a message to {args.get('to', '?')}"
    if action == "post_public":
        return f"Post publicly: {str(args.get('text', ''))[:80]}"
    if action == "spend_money":
        return f"Spend {args.get('amount_cents', '?')} cents"
    if action == "delete":
        return f"Delete {args.get('target', '?')}"
    if action == "run_command":
        return f"Run command: {args.get('command', '?')}"
    return f"{action}: {json.dumps(args)[:120]}"


# ── posting back to the Amelia server ────────────────────────────────────────
#
# Modeled on api/runner_client.py's HttpRunnerClient: Bearer auth, no-redirect
# opener (a redirect could otherwise smuggle the run token to another host),
# scheme validation, and — the one rule that matters most here — the token is
# NEVER included in any log line, exception message, or emitted event.

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def post_callback(callback_url: str, token: str, payload: dict) -> bool:
    """POST one batch to the runner callback. Retries with backoff. Returns
    True on any 2xx; never raises, never logs the token."""
    scheme = urllib.parse.urlsplit(callback_url).scheme.lower()
    if scheme not in ("http", "https"):
        return False
    body = dict(payload)
    body["token"] = token
    data = json.dumps(body).encode()
    delay = CALLBACK_BACKOFF_BASE
    for attempt in range(1, CALLBACK_MAX_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(
                callback_url, data=data,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            opener = urllib.request.build_opener(_NoRedirect)
            with opener.open(req, timeout=15) as resp:
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500:
                return False  # not retryable — a 401/404 will not heal itself
        except Exception:
            pass
        if attempt < CALLBACK_MAX_ATTEMPTS:
            time.sleep(delay)
            delay *= 2
    return False


# ── the batching emitter used by run_bot_steps ───────────────────────────────

class _CallbackEmitter:
    """Collects events for one run and flushes them to callback_url. The
    'done' emit always flushes synchronously so a caller waiting on the run's
    terminal state (a test, or a poll) observes it promptly."""

    def __init__(self, callback_url: str, token: str, run_id: str) -> None:
        self.callback_url = callback_url
        self.token = token
        self.run_id = run_id
        self.events: list[dict] = []
        self.approval_requests: list[dict] = []
        self.tasks: list[dict] = []
        # Files fetch_media saved this run — see api/amelia_bots.py's
        # fetch_media and SPEC's computer-runner callback shape. Additive: a
        # server build that predates this key simply ignores it.
        self.attachments: list[dict] = []

    def __call__(self, emit_kind: str, **kw) -> None:
        if emit_kind == "event":
            self.events.append({"kind": kw["kind"], "body": kw.get("body", ""), "data": kw.get("data", {})})
            self._flush(done=False)
        elif emit_kind == "approval_request":
            self.approval_requests.append({
                "action": kw["action"], "summary": kw["summary"],
                "payload": kw["payload"], "origin": kw["origin"],
            })
            self._flush(done=False)
        elif emit_kind == "task":
            self.tasks.append({"title": kw["title"], "status": kw["status"]})
            self._flush(done=False)
        elif emit_kind == "attachment":
            self.attachments.append({
                "filename": kw["filename"], "bytes": kw["bytes"],
                "mime": kw["mime"], "sha256": kw["sha256"], "path": kw["path"],
            })
            self._flush(done=False)
        elif emit_kind == "done":
            self._flush(done=True, error=kw.get("error"))

    def _flush(self, *, done: bool, error: str | None = None) -> None:
        payload = {
            "events": self.events, "approval_requests": self.approval_requests,
            "tasks": self.tasks, "attachments": self.attachments, "done": done,
        }
        if error:
            payload["error"] = error
        post_callback(self.callback_url, self.token, payload)
        self.events, self.approval_requests, self.tasks, self.attachments = [], [], [], []


def start_run(req: dict) -> None:
    """Submit a validated run request to the bounded pool."""
    emitter = _CallbackEmitter(req["callback_url"], req["token"], req["run_id"])

    def _work():
        try:
            run_bot_steps(req, emitter)
        except Exception as exc:
            # This is the backstop: run_bot_steps catches every tool-call and
            # model-call failure itself (each reported above, at its own call
            # site), so anything reaching here is a bug in the runner loop's
            # own control flow, not an expected tool/model failure — always
            # worth reporting.
            _report_bot_error("bots:runner", exc, req)
            emitter("event", kind="system", body=f"runner error: {type(exc).__name__}", data={})
            emitter("done", done=True, error="runner_exception")

    _POOL.submit(req["run_id"], _work)


# ── status / capacity ────────────────────────────────────────────────────────

def status_snapshot() -> dict:
    pool = _POOL.status()
    local = discover_local_models()
    # Discovery-only cost (a couple of tiny HTTP probes, no generation), so
    # this stays accurate even while BOTS_FAKE_MODEL=1 skips real generation
    # for actual runs — same as `local_models` above, which is unconditional.
    try:
        chosen_model = choose_model_endpoint("balanced", None).get("model")
    except NoLocalModelError:
        chosen_model = None
    # Every model actually discovered, across every reachable provider —
    # deduped, sorted for a stable order. Nothing here is filtered by name:
    # not by the automatic-default preference (`is_deprioritized_default`,
    # which only affects which model auto-selection PICKS, not what's
    # reported as present) and not by `cannot_chat` either — an embedding/
    # vision model the user has pulled is still a model on their machine.
    all_models = sorted({m for entry in local for m in entry.get("models", []) if m})
    return {
        "running": pool["running"],
        "queued": pool["queued"],
        "max_parallel": configured_max_parallel(),
        "local_models": all_models,
        "chosen_model": chosen_model,
        "paused": is_paused(),
        "media_fetch": media_fetch_capability(),
    }


def media_fetch_capability() -> dict:
    """{direct: true, extractor: 'yt-dlp'|None} — so the server and apps can
    tell whether THIS machine can fetch media before assigning that work to
    it. `direct` is always true: the SSRF-guarded direct download path has
    no external dependency. `extractor` names the page-URL extractor only
    when one is actually found on PATH right now (never assumed, never
    installed by this check)."""
    try:
        from api.amelia_media_extractor import extractor_available
        extractor = "yt-dlp" if extractor_available() else None
    except Exception:
        extractor = None
    return {"direct": True, "extractor": extractor}


def measure_capacity(levels: tuple[int, ...] = (1, 2, 4, 8), samples_per_level: int = 3) -> dict:
    """Run short generations at increasing concurrency and pick max_parallel
    as the highest level whose p95 time-to-first-token stays <= 3s.

    Uses the fake model under BOTS_FAKE_MODEL=1 (deterministic, instant) so
    tests can assert the selection logic without real inference; otherwise
    calls the model `choose_model_endpoint` picks (never a model that
    `cannot_chat` — embedding/vision-only — though an uncensored/role-play
    local model is a perfectly usable pick here; see `select_model`).

    The model is warmed with one untimed call BEFORE any timing starts
    (`_warm_model`) — a cold load can be many seconds for a large model, and
    without this step that cost lands entirely on whichever concurrency
    level happens to go first, which is exactly what made the very first
    measurement on this feature read 3.1 tok/s at n=1 for a model the same
    hardware can drive much faster once it's actually loaded.
    """
    if fake_model_enabled():
        endpoint = None
    else:
        endpoint = choose_model_endpoint("balanced", None)

    _warm_model(endpoint)

    results = []
    for n in levels:
        ttfts = []
        toks = []

        def _one_call(n=n):
            return _timed_generation(endpoint, n, levels)

        for _ in range(samples_per_level):
            threads_results: list[tuple[float, float]] = []
            lock = threading.Lock()
            barrier_threads = []

            def _runner():
                r = _one_call()
                with lock:
                    threads_results.append(r)

            for _ in range(n):
                t = threading.Thread(target=_runner)
                barrier_threads.append(t)
                t.start()
            for t in barrier_threads:
                t.join()
            for ttft, tok_s in threads_results:
                ttfts.append(ttft)
                toks.append(tok_s)

        ttfts.sort()
        p95_idx = max(0, int(round(0.95 * (len(ttfts) - 1))))
        p95_ms = int(ttfts[p95_idx] * 1000) if ttfts else 0
        tok_s = round(sum(toks) / len(toks), 2) if toks else 0.0
        results.append({"n": n, "ttft_p95_ms": p95_ms, "tok_s": tok_s})

    max_parallel = 1
    for level in results:
        if level["ttft_p95_ms"] <= 3000:
            max_parallel = level["n"]
        else:
            break

    result = {
        "model": (endpoint or {}).get("model") if endpoint else "fake-model",
        "levels": results,
        "max_parallel": max_parallel,
        "measured_at": time.time(),
    }
    _save_capacity(result)
    return result


# ── HTTP glue for api/routes.py ──────────────────────────────────────────────
#
# Pure (status_code, payload) returns — matching the rest of the codebase's
# convention that route handlers own response writing (j()/bad()) while
# feature modules return data (see api/background.py's get_results()).

def handle_run_request(handler, body: dict) -> tuple[int, dict]:
    if not is_loopback_client(handler):
        return 403, {"error": "forbidden"}
    if is_paused():
        return 409, {"error": "paused"}
    try:
        req = validate_run_request(body)
    except ValidationError as exc:
        return 400, {"error": str(exc)}
    start_run(req)
    return 202, {"ok": True, "run_id": req["run_id"]}


def handle_status_request(handler) -> tuple[int, dict]:
    if not is_loopback_client(handler):
        return 403, {"error": "forbidden"}
    return 200, status_snapshot()


def handle_pause_request(handler, body: dict) -> tuple[int, dict]:
    if not is_loopback_client(handler):
        return 403, {"error": "forbidden"}
    if not isinstance(body, dict) or not isinstance(body.get("paused"), bool):
        return 400, {"error": "'paused' must be a boolean"}
    set_paused(body["paused"])
    return 200, {"paused": body["paused"]}


def handle_model_request(handler, body: dict) -> tuple[int, dict]:
    """POST /api/amelia/bots/model {model: string|null} — the override
    GET /api/amelia/bots/status reports back as `chosen_model` once it wins
    selection. Any local model, including an uncensored/role-play one, is
    accepted and honored here; an embedding/vision-only model is accepted
    but never actually used because it `cannot_chat` — see `select_model`."""
    if not is_loopback_client(handler):
        return 403, {"error": "forbidden"}
    if not isinstance(body, dict) or "model" not in body:
        return 400, {"error": "'model' is required (a string, or null to clear it)"}
    model = body["model"]
    if model is not None and not isinstance(model, str):
        return 400, {"error": "'model' must be a string or null"}
    set_chosen_model_override(model or None)
    return 200, {"chosen_model_override": get_chosen_model_override()}


def handle_capacity_measure_request(handler, body: dict) -> tuple[int, dict]:
    if not is_loopback_client(handler):
        return 403, {"error": "forbidden"}
    try:
        result = measure_capacity()
    except NoLocalModelError as exc:
        return 200, {"error": "no_local_model", "message": str(exc)}
    return 200, result


def handle_capacity_get_request(handler) -> tuple[int, dict]:
    if not is_loopback_client(handler):
        return 403, {"error": "forbidden"}
    cap = load_capacity()
    if cap is None:
        return 200, {"model": None, "levels": [], "max_parallel": DEFAULT_MAX_PARALLEL, "measured_at": None}
    return 200, cap

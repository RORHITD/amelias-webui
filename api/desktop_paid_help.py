"""Turn-scoped access to Amelia's metered relay for the desktop worker."""

from contextlib import contextmanager
from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from api.amelia_escalation import (
    PAYER_HEADER,
    classify_result,
    climb_message,
    continuation_prompt,
    fallback_entries,
    ladder,
    next_rung,
    policy_from_headers,
    rung_label,
    takeover_message,
    terminal_stop,
)

from api.desktop_document_readers import DESKTOP_RELAY_MAX_BYTES as _MAX_BODY
_OUTCOMES = {
    "tool_errors": "tool_error", "loop": "tool_error", "out_of_steps": "truncated",
    "context": "too_long", "refused": "refused", "timeout": "timeout",
    "empty": "empty", "unreachable": "unreachable", "unfinished": "error",
    "build_incomplete": "truncated",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _machine_token():
    try:
        token = json.loads((Path.home() / ".amelia" / "machine.json").read_text())["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return token if isinstance(token, str) else ""


def _api_origin():
    origin = os.getenv("AMELIA_API", "https://api.ameliasagent.com").rstrip("/")
    try:
        url = urlsplit(origin)
        if (url.scheme == "https" or (
            url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        )) and url.hostname and not (url.username or url.password or url.path or url.query or url.fragment):
            return origin
    except ValueError:
        pass
    return ""


def request_reconcilable_paid_help(headers, body):
    """Keep desktop paid help dormant until Accounts can look up a lost receipt."""
    return None


def request_paid_help(headers, body):
    """Accept policy only from the machine connector and verify payer at the API."""
    from hashlib import sha256

    policy = policy_from_headers(headers)
    if not policy.escalation_allowed:
        return None
    machine_token = _machine_token()
    proof = headers.get("x-amelia-connector", "")
    if not machine_token or not hmac.compare_digest(
        str(proof).encode(), sha256(("amelia-connector:" + machine_token).encode()).hexdigest().encode()
    ):
        return None
    origin = _api_origin()
    if not origin:
        return None
    return PaidHelp(policy, machine_token, origin, body.get("turn_budget_cents"))


def _openai_stream(answer):
    """The accounts relay returns one JSON object. Adapt it for streaming clients."""
    base = {key: answer[key] for key in ("id", "created", "model") if key in answer}
    base["object"] = "chat.completion.chunk"
    chunks = []
    for choice in answer.get("choices", []):
        delta = dict(choice.get("message") or {})
        if "tool_calls" in delta:
            delta["tool_calls"] = [
                {**call, "index": index} for index, call in enumerate(delta["tool_calls"] or [])
            ]
        index = choice.get("index", 0)
        chunks.append({**base, "choices": [{"index": index, "delta": delta, "finish_reason": None}]})
        chunks.append({**base, "choices": [{
            "index": index, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop",
        }]})
    if isinstance(answer.get("usage"), dict):
        chunks.append({**base, "choices": [], "usage": answer["usage"]})
    return "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks).encode() + b"data: [DONE]\n\n"


class PaidHelp:
    def __init__(self, policy, machine_token, origin, approved_budget=None):
        self.policy = policy
        self._token = machine_token
        self._origin = origin
        self._approved_budget = approved_budget
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        self.billed_cents = 0.0
        self.billed_by_model = {}
        self.notes = []
        self.receipt_incomplete = False
        self._charge_lock = threading.Lock()
        self._request_settled = threading.Event()
        self._request_settled.set()
        self._request_active = False
        self.denied = False
        self.rung = None
        self._slug = None

    def _post(self, endpoint, body, timeout):
        raw = json.dumps(body, ensure_ascii=False).encode()
        if len(raw) > _MAX_BODY:
            return 413, {"error": "This message is too large for paid help. Try smaller files."}
        request = Request(
            self._origin + endpoint, data=raw,
            headers={"Content-Type": "application/json", PAYER_HEADER: self.policy.payer,
                     "X-Machine-Token": self._token},
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                content = response.read(8_000_001)
                answer = json.loads(content) if len(content) <= 8_000_000 else None
                return response.status, answer if isinstance(answer, dict) else {}
        except HTTPError as exc:
            try:
                answer = json.loads(exc.read(65_536))
            except (OSError, ValueError):
                answer = None
            return exc.code, answer if isinstance(answer, dict) else {}
        except (OSError, ValueError):
            return 502, {}

    def choose(self, local_model, task, reason, cancelled):
        """The accounts API decides the first rung and authorizes each climb."""
        if (cancelled.is_set() or self.denied or self.receipt()["paid_help_receipt_pending"]
                or (self.rung and not next_rung(self.policy, self.rung))):
            return None
        if self._approved_budget is not None:
            self.notes.append("Amelia couldn’t verify your approved limit. No paid help was started.")
            return None
        status, answer = self._post("/v1/machines/next-model", {
            "token": self._token, "model": self._slug or ("local:" + local_model),
            "outcome": _OUTCOMES.get(reason, "error"), "task": task[:4000],
            "startedLocal": True,
        }, 12)
        if cancelled.is_set():
            return None
        rung, slug = answer.get("rung"), answer.get("to")
        allowed = dict(ladder(self.policy))
        if status != 200 or not isinstance(rung, str) or rung not in allowed or not isinstance(slug, str) or not slug:
            note = answer.get("ask") or answer.get("reason")
            if isinstance(note, str) and note:
                self.notes.append(note[:500])
            return None
        if self.rung and (rung, allowed[rung]) != next_rung(self.policy, self.rung):
            return None
        previous = rung_label(self.rung)
        self.rung, self._slug = rung, slug
        return climb_message(previous, allowed[rung]) if previous else takeover_message(allowed[rung], reason)

    def receipt(self):
        with self._charge_lock:
            return {
                "escalation_notes": list(self.notes),
                "paid_help_model": ", ".join(self.billed_by_model) or None,
                "paid_help_by_model": dict(self.billed_by_model),
                "paid_help_cents": self.billed_cents,
                "paid_help_receipt_pending": self.receipt_incomplete or self._request_active,
            }

    @contextmanager
    def engine_route(self, cancelled, session_id, project_id, note, announce):
        """Expose only the authorized rung on an ephemeral, authenticated loopback port."""
        relay = self
        route_key, secret = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        rung = self.rung
        closed = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if (
                    self.path != f"/api/amelia/relay/{route_key}/v1/chat/completions"
                    or not hmac.compare_digest(
                        self.headers.get("Authorization", "").encode(), f"Bearer {secret}".encode()
                    )
                ):
                    self.send_error(404)
                    return
                try:
                    self.connection.settimeout(10)
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= _MAX_BODY:
                        self.send_error(413)
                        return
                    body = json.loads(self.rfile.read(length))
                except (OSError, ValueError):
                    self.send_error(400)
                    return
                if not isinstance(body, dict) or body.get("model") != rung:
                    self.send_error(400)
                    return
                with relay._charge_lock:
                    rejected = (closed.is_set() or cancelled.is_set() or relay.denied
                                or relay.rung != rung or relay._request_active
                                or relay.receipt_incomplete)
                    if not rejected:
                        relay._request_settled.clear()
                        relay._request_active = True
                if rejected:
                    self.send_error(409)
                    return
                stream = body.pop("stream", False) is True
                body.update(session=session_id, project=project_id)
                try:
                    status, answer = relay._post("/v1/machines/model", body, 185)
                except Exception:
                    with relay._charge_lock:
                        relay.receipt_incomplete = True
                        relay._request_active = False
                        relay._request_settled.set()
                    raise
                announce_note = False
                with relay._charge_lock:
                    relay._request_active = False
                    if status == 200:
                        receipt = answer.get("_amelia")
                        amount = receipt.get("billedCents") if isinstance(receipt, dict) else None
                        if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
                            relay.billed_cents += amount
                            if amount:
                                label = rung_label(rung)
                                relay.billed_by_model[label] = relay.billed_by_model.get(label, 0) + amount
                        else:
                            relay.receipt_incomplete = True
                        if note not in relay.notes:
                            relay.notes.append(note)
                            announce_note = True
                    else:
                        relay.denied = True
                        relay.receipt_incomplete |= status >= 500
                        denial = answer.get("error")
                        if isinstance(denial, str) and denial:
                            relay.notes.append(denial[:500])
                    relay._request_settled.set()
                if announce_note and not closed.is_set() and not cancelled.is_set():
                    announce(note)
                content_type = "application/json"
                if status == 200 and stream:
                    data = _openai_stream(answer)
                    content_type = "text/event-stream"
                elif status == 200:
                    data = json.dumps(answer).encode()
                else:
                    data = json.dumps({"error": {"message": "Paid help could not continue."}}).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        try:
            route = next(entry for entry in fallback_entries(
                self.policy, f"http://127.0.0.1:{server.server_port}", route_key,
            ) if entry["model"] == rung)
            route["api_key"] = secret
            thread.start()
            try:
                yield route
            finally:
                with self._charge_lock:
                    closed.set()
                server.shutdown()
                thread.join()
        finally:
            server.server_close()


def continued_tool_result(raw, limit=8192):
    """Keep the beginning and end of long output for a replacement model."""
    if isinstance(raw, str):
        text = raw
    elif isinstance(raw, dict):
        text = json.dumps(raw, ensure_ascii=False, default=str)
    else:
        text = str(raw or "")
    if len(text) <= limit:
        return text
    marker = "\n[output omitted]\n"
    half = (limit - len(marker)) // 2
    return text[:half] + marker + text[-half:]


def paid_help_message_fits(message):
    """Reject a message that already exceeds the relay limit before engine overhead."""
    return len(json.dumps({"messages": [{"role": "user", "content": message}]},
                          ensure_ascii=False).encode()) < _MAX_BODY


def run_with_paid_help(help_turn, cancelled, local_model, task, session_id, project_id,
                       *, run_local, run_paid, notice, looped, tool_limit, has_reply, message=None):
    """Run the local model and resume the same task only on authorized rungs."""
    if cancelled.is_set():
        return {"interrupted": True}
    failure = None

    def run(call):
        nonlocal failure
        failure = None
        try:
            result = call()
        except Exception as exc:
            kind = type(exc).__name__
            if isinstance(exc, TimeoutError) or kind == "APITimeoutError":
                reason = "timeout"
            elif isinstance(exc, ConnectionError) or kind == "APIConnectionError":
                reason = "unreachable"
            else:
                raise
            failure = exc
            return {"completed": False, "error": str(exc)}, reason
        loop_interrupt = looped()
        if cancelled.is_set() or terminal_stop(result, loop_interrupt=loop_interrupt):
            return result, None
        if loop_interrupt:
            return result, "loop"
        if isinstance(result, dict):
            if tool_limit(result):
                return result, "out_of_steps"
            why = classify_result(result)
            if result.get("_desktop_build_incomplete") is True and why not in {"refused", "timeout", "tool_errors", "context", "unreachable"}:
                return result, "build_incomplete"
            if why:
                return result, why
            if not str(result.get("final_response") or "").strip() and not has_reply(result):
                return result, "empty"
        return result, None

    result, reason = run(run_local)
    if reason and message is not None and not paid_help_message_fits(message):
        error = "These files are too large for paid help. Attach smaller copies or fewer files and try again."
        return {"completed": False, "error": error, "final_response": error}
    while reason and not cancelled.is_set():
        note = help_turn.choose(local_model, task, reason, cancelled)
        if not note or cancelled.is_set():
            break
        disclosure = note + " Paid help may receive your prompt and relevant file content."
        if disclosure not in help_turn.notes:
            help_turn.notes.append(disclosure)
        notice(disclosure)
        with help_turn.engine_route(cancelled, session_id, project_id, disclosure, notice) as route:
            if cancelled.is_set():
                break
            result, reason = run(partial(run_paid, route, continuation_prompt(reason)))
    if failure is not None and not cancelled.is_set() and not help_turn.notes:
        raise failure
    if reason and help_turn.notes and not cancelled.is_set() and isinstance(result, dict):
        return {**result, "_desktop_build_incomplete": True}
    return result

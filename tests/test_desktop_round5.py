"""Desktop release regressions against isolated runtimes and accounts stubs."""

from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile

import pytest


@contextmanager
def accounts_stub(decisions):
    requests = []
    unexpected = []

    class StubServer(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            unexpected.append("Accounts stub handler failed")
            super().handle_error(request, client_address)

    class Accounts(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, dict(self.headers.items()), body))
            if self.path == "/v1/machines/next-model":
                status, answer = decisions.pop(0)
            else:
                status, answer = 200, {
                    "id": "reply", "created": 1, "model": body["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Finished"},
                                 "finish_reason": "stop"}],
                    "_amelia": {"billedCents": 1.25},
                }
            raw = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with StubServer(("127.0.0.1", 0), Accounts) as server:
        task = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        task.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            task.join()
            assert unexpected == []


def policy_headers(pool="both", cap="builder"):
    return {
        "x-amelia-pool": pool, "x-amelia-rung-cap": cap, "x-amelia-payer": "sender-token",
        "x-amelia-connector": sha256(b"amelia-connector:machine-token").hexdigest(),
    }


def make_help(monkeypatch, origin, headers=None, body=None):
    from api import desktop_paid_help

    monkeypatch.setattr(desktop_paid_help, "_machine_token", lambda: "machine-token")
    monkeypatch.setenv("AMELIA_API", origin)
    return desktop_paid_help.request_paid_help(headers or policy_headers(), body or {})


def finish(thunk, local, paid, *, cancel=None, looped=lambda: False):
    from api.desktop_paid_help import run_with_paid_help

    return run_with_paid_help(
        thunk, cancel or Event(), "coding:7b", "Use blue and save preferences", "private-session",
        "one-project", run_local=local, run_paid=paid, notice=lambda _: None, looped=looped,
        tool_limit=lambda result: result.get("turn_exit_reason") == "max_iterations_reached",
        has_reply=lambda _: False,
    )


def test_paid_help_gates_build_rung_and_uses_verified_sender_and_ledger(monkeypatch):
    with accounts_stub([(200, {"to": "gpt-6.2-sol", "rung": "builder"})]) as (origin, requests):
        helper = make_help(monkeypatch, origin)

        def paid(route, continuation):
            assert route["model"] == "builder"
            assert "Check what is already" in continuation
            assert "machine-token" not in repr(route)
            url = route["base_url"] + "/chat/completions"
            data = json.dumps({"model": "builder", "stream": True,
                               "messages": [{"role": "user", "content": "Use blue"}]}).encode()
            request = Request(url, data=data)
            with pytest.raises(HTTPError) as invalid:
                urlopen(request, timeout=2)
            assert invalid.value.code == 404
            request.add_header("Authorization", "Bearer " + route["api_key"])
            with urlopen(request, timeout=2) as reply:
                assert reply.headers["Content-Type"] == "text/event-stream"
                content = reply.read()
            assert b"Finished" in content and content.endswith(b"data: [DONE]\n\n")
            return {"completed": True, "final_response": "Finished"}

        result = finish(helper, lambda: {"completed": False, "turn_exit_reason": "max_iterations_reached"}, paid)
        assert result["completed"]
        assert [request[0] for request in requests] == ["/v1/machines/next-model", "/v1/machines/model"]
        assert requests[0][2]["model"] == "local:coding:7b"
        assert requests[0][2]["outcome"] == "truncated"
        for _, headers, _ in requests:
            assert {k.lower(): v for k, v in headers.items()}["x-amelia-payer"] == "sender-token"
            assert headers["X-Machine-Token"] == "machine-token"
        assert requests[1][2]["session"] == "private-session"
        assert requests[1][2]["project"] == "one-project"
        assert helper.receipt()["paid_help_cents"] == 1.25
        assert "Builder is taking over" in helper.receipt()["escalation_notes"][0]


@pytest.mark.parametrize("pool", ["own", "house", ""])
def test_own_and_missing_policy_cannot_open_paid_help(monkeypatch, pool):
    headers = policy_headers(pool)
    assert make_help(monkeypatch, "http://127.0.0.1:1", headers) is None
    forged = {**policy_headers(), "x-amelia-connector": "wrong"}
    assert make_help(monkeypatch, "http://127.0.0.1:1", forged) is None


@pytest.mark.parametrize("outcome", ["loop", "empty", "bad tool", "refused", "timeout"])
def test_denied_or_cancelled_turn_never_calls_paid_model(monkeypatch, outcome):
    with accounts_stub([(200, {"to": "", "ask": "Approve the model before it can continue."})]) as (origin, requests):
        helper = make_help(monkeypatch, origin)
        errors = {
            "loop": "repeated",
            "empty": "empty response",
            "bad tool": "invalid tool call",
            "refused": "model refused",
        }

        def local():
            if outcome == "timeout":
                raise TimeoutError("Local model timed out")
            return {"completed": False, "error": errors[outcome]}

        def unexpected(*args):
            pytest.fail("A denied turn started a paid model")

        finish(helper, local, unexpected, looped=lambda: outcome == "loop")
        assert helper.receipt()["paid_help_cents"] == 0
        assert [request[0] for request in requests] == ["/v1/machines/next-model"]
        assert requests[0][2]["outcome"] == {
            "loop": "tool_error", "empty": "empty", "bad tool": "tool_error",
            "refused": "refused", "timeout": "timeout",
        }[outcome]
        cancelled = Event()
        cancelled.set()
        finish(helper, lambda: {"completed": False}, unexpected, cancel=cancelled)
        finish(helper, lambda: {"completed": True, "final_response": "Free"}, unexpected)
        assert len(requests) == 1


def test_ladder_advances_one_rung_and_stops_at_trial_cap(monkeypatch):
    decisions = [(200, {"to": "gpt-6-luna", "rung": "fast"}),
                 (200, {"to": "gpt-6.2-sol", "rung": "builder"})]
    with accounts_stub(decisions) as (origin, requests):
        helper = make_help(monkeypatch, origin)
        asked = []

        def paid(route, _):
            asked.append(route["model"])
            return {"completed": False, "error": "model refused"}

        finish(helper, lambda: {"completed": False}, paid)
        assert asked == ["fast", "builder"]
        assert [row[2]["model"] for row in requests] == ["local:coding:7b", "gpt-6-luna"]


def test_inflight_paid_request_is_pending_after_route_closes(monkeypatch):
    with accounts_stub([(200, {"to": "gpt-6-luna", "rung": "fast"})]) as (origin, requests):
        helper = make_help(monkeypatch, origin)
        cancelled, started, release = Event(), Event(), Event()
        post = helper._post

        def delayed(endpoint, body, timeout):
            if endpoint == "/v1/machines/model":
                started.set()
                assert release.wait(5)
            return post(endpoint, body, timeout)

        monkeypatch.setattr(helper, "_post", delayed)
        note = helper.choose("coding:7b", "Build it", "empty", cancelled)
        with helper.engine_route(cancelled, "session", "project", note, lambda _: None) as route:
            def call():
                request = Request(route["base_url"] + "/chat/completions",
                                  data=b'{"model":"fast"}',
                                  headers={"Authorization": "Bearer " + route["api_key"]})
                with urlopen(request, timeout=5) as response:
                    response.read()

            worker = Thread(target=call)
            worker.start()
            assert started.wait(5)
        try:
            assert helper.receipt()["paid_help_receipt_pending"] is True
            assert helper.choose("coding:7b", "Build it", "timeout", cancelled) is None
        finally:
            release.set()
            worker.join(5)
        assert helper.receipt()["paid_help_cents"] == 1.25
        assert helper.receipt()["paid_help_receipt_pending"] is False
        assert len(requests) == 2


def test_workspace_history_and_route_are_scoped(tmp_path, monkeypatch):
    from api import desktop_session, local_runtimes

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with pytest.raises(ValueError, match="isn't saved"):
        desktop_session.project_workspace("missing-project", False)
    assert desktop_session.project_workspace("blue-site", True) == str(tmp_path / "Amelia Projects" / "blue-site")
    with pytest.raises(ValueError, match="already exists"):
        desktop_session.project_workspace("blue-site", True)
    scope = "01234567-89ab-4cde-8fab-0123456789ab"
    assert desktop_session.project_workspace("blue-site", True, scope) == str(
        tmp_path / "Amelia Projects" / "Companies" / scope / "blue-site"
    )
    with pytest.raises(ValueError):
        desktop_session.project_workspace("../other-project", True)
    assert desktop_session.conversation_history([
        {"role": "user", "content": "Use blue", "attachments": [{"path": "/private"}]},
        {"role": "tool", "content": "internal result"},
        {"role": "assistant", "content": "error", "_error": True},
    ]) == [{"role": "user", "content": "Use blue"}]
    found = [
        {"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "models": ["gemma3:4b", "qwen:7b"]},
        {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1", "models": ["gemma3:4b"]},
    ]
    resolve = local_runtimes.resolve_desktop_route
    assert resolve("gemma3:4b", "custom:lm-studio", found=found) == (
        "gemma3:4b", "custom:lmstudio", "http://127.0.0.1:1234/v1",
    )
    assert resolve("qwen:7b", "custom:lmstudio", found=found) is None


def test_xlsx_formula_without_cached_value_is_readable(tmp_path):
    from api.desktop_document_readers import _read_xlsx

    sheet = tmp_path / "formula.xlsx"
    with ZipFile(sheet, "w") as archive:
        archive.writestr("xl/workbook.xml", '<workbook><sheet name="Totals" sheetId="1"/></workbook>')
        archive.writestr("xl/worksheets/sheet1.xml", '<worksheet><row><c r="B1"><f>3+4</f></c></row></worksheet>')
    assert _read_xlsx(sheet) == "--- sheet: Totals ---\n,=3+4"


def test_pdf_fallback_decodes_octal_escapes_and_escaped_parentheses():
    from api.desktop_document_readers import _pdf_text_from_streams

    assert _pdf_text_from_streams(br"stream" + b"\n" + br"BT (Caf\351 \050HQ\051) Tj ET endstream") == "Café (HQ)"


def test_jpeg_with_only_marker_bytes_is_rejected():
    from api.streaming import _desktop_image_complete

    assert not _desktop_image_complete(b"\xff\xd8\xff\xe0\xff\xd9", "image/jpeg")


@pytest.mark.parametrize("attempt", ["loop", "repeated_ids", "runtime_lost", "refused_build", "instructions_only", "apologetic_refusal", "failed_checks", "checks_on_fast", "exhausted_checks", "read_then_instructions", "save_instructions", "local_success", "cargo_rerun", "npm_probe",
    "pnpm_failure", "subdirectory_failure", "copy_instructions", "explicit_photo", "automatic_photo", "compound_rerun", "npm_color_rerun", "npm_no_color_rerun", "npm_run_script_rerun", "npm_workspaces_failure", "npm_run_script_failure", "fast_refusal", "fast_incomplete_refusal", "fast_apologetic_refusal", "fast_partial", "fast_partial_status", "project_advice", "unbuilt_claim", "markup_only", "unrelated_chat", "free_with_history", "free_error", "free_stop"])
def test_streaming_worker_starts_local_then_finishes_through_paid_relay(tmp_path, monkeypatch, attempt):
    from queue import Queue
    from api import local_runtimes, models, streaming
    from api.config import SESSION_AGENT_CACHE

    fast_refusal = attempt in {"fast_refusal", "fast_incomplete_refusal", "fast_apologetic_refusal"}
    fast_partial = attempt in {"fast_partial", "fast_partial_status"}
    repeat_ids_on_fast = attempt == "repeated_ids"
    exhausted = attempt == "exhausted_checks"
    checks_on_fast = attempt in {"checks_on_fast", "exhausted_checks"}
    climbs = repeat_ids_on_fast or checks_on_fast
    runtime_lost = attempt == "runtime_lost"
    local_success = attempt in {"local_success", "cargo_rerun", "npm_probe", "compound_rerun", "npm_color_rerun", "npm_no_color_rerun", "npm_run_script_rerun", "project_advice", "unrelated_chat"}
    failed_checks = attempt in {"failed_checks", "pnpm_failure", "subdirectory_failure", "npm_workspaces_failure", "npm_run_script_failure"}
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", tmp_path / "_index.json")
    monkeypatch.setattr(streaming, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(local_runtimes, "detect", lambda: [] if runtime_lost else [{
        "provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "models": ["coding:7b"],
    }])
    monkeypatch.setattr(local_runtimes, "verified_desktop_model", lambda *_: True)
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda *_: None)
    monkeypatch.setattr("api.config._resolve_cli_toolsets", lambda *_: [])
    monkeypatch.setattr("api.config.get_config_for_profile_home", lambda *_: {})
    session = models.Session(session_id="desktop-round5", model="coding:7b",
                             model_provider="custom:ollama", workspace=str(tmp_path))
    attachments = None
    if attempt in {"explicit_photo", "automatic_photo"}:
        from PIL import Image

        image = tmp_path / "photo.png"
        Image.new("RGB", (2, 2)).save(image)
        attachments = [{"path": str(image), "mime": "image/png"}]
        monkeypatch.setattr(local_runtimes, "detect", lambda: [
            {"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1",
             "models": ["coding:7b"]},
            {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1",
             "models": ["vision"], "pick": "vision"},
        ])
        monkeypatch.setattr(local_runtimes, "desktop_vision_model", lambda route: route[0] == "vision")
        if attempt == "explicit_photo":
            session.model_explicit_pick_signature = models.model_explicit_pick_signature(
                session.model, session.model_provider
            )
    session.project_id = None if attempt == "unrelated_chat" else "test-project"
    stream_id = "desktop-round5-stream"
    prompt = "Say hello" if attempt == "unrelated_chat" else "Build a small website with a blue heading"
    if attempt == "project_advice":
        prompt = "Explain how I could build the site. Only give instructions. Do not edit files."
    elif attempt in {"unbuilt_claim", "markup_only"}:
        prompt = "Build and test a three-page site"
    free = attempt in {"free_with_history", "free_error", "free_stop"}
    if free:
        session.estimated_cost = 0.125
    session.active_stream_id = stream_id
    session.pending_user_message = prompt
    session.pending_started_at = 123.0
    session.save()
    q = Queue()
    monkeypatch.setitem(streaming.STREAMS, stream_id, q)
    monkeypatch.setattr(streaming, "get_session", lambda _: session)
    used = []

    class StubAgent:
        def __init__(self, tool_start_callback=None, tool_complete_callback=None, **kwargs):
            self.kwargs = kwargs
            self.stream = kwargs.get("stream_delta_callback")
            self.model = kwargs["model"]
            self.session_id = kwargs["session_id"]
            self.tool_start_callback = tool_start_callback
            self.tool_complete_callback = tool_complete_callback
            self.context_compressor = None
            self._last_error = None
            self.session_estimated_cost_usd = 0.37

        def run_conversation(self, **kwargs):
            used.append(self.model)
            if attempt == "free_error":
                raise RuntimeError("Local test failure")
            messages = [{"role": "user", "content": prompt, "timestamp": 123.0}]
            if self.model == "vision":
                assert any(part["type"] == "image_url" for part in kwargs["user_message"])
                self.write_page()
                return {"messages": messages, "completed": True, "final_response": "Photo read."}
            if self.model == "coding:7b":
                if fast_partial:
                    self.stream("I can't build that.")
                replies = {
                    "refused_build": "I can't build that.",
                    "fast_refusal": "I can't build that.",
                    "fast_partial": "I can't build that.",
                    "fast_partial_status": "I can't build that.",
                    "fast_incomplete_refusal": "I can't build that.",
                    "fast_apologetic_refusal": "I can't build that.",
                    "instructions_only": "Create index.html and paste this code into it.",
                    "apologetic_refusal": "Sorry, I cannot create websites.",
                    "copy_instructions": "Copy this into index.html to make your page.",
                    "project_advice": "Here is how you could build it.",
                    "unbuilt_claim": "Done! I built all three pages.",
                    "markup_only": "<html></html>",
                }
                if attempt == "read_then_instructions":
                    self.tool_start_callback("read", "read_file", {"path": "brief.txt"})
                    self.tool_complete_callback("read", "read_file", {"path": "brief.txt"}, "Build a website")
                    return {"messages": messages, "completed": True, "final_response": replies["instructions_only"]}
                if attempt == "save_instructions":
                    return {"messages": messages, "completed": True,
                            "final_response": "Save the following as index.html."}
                if attempt == "unrelated_chat":
                    return {"messages": messages, "completed": True, "final_response": ""}
                if attempt == "compound_rerun":
                    for step, command, code in [
                        ("initial", "cd web && npm run build && npm test", 1),
                        ("build", "cd web && npm run build", 0),
                        ("test", "cd web && npm test", 0),
                    ]:
                        args = {"command": command}
                        self.tool_start_callback(step, "terminal", args)
                        self.tool_complete_callback(step, "terminal", args, {"exit_code": code})
                    messages.append({"role": "assistant", "content": "Build and tests passed."})
                    return {"messages": messages, "completed": True, "final_response": "Build and tests passed."}
                if attempt == "project_advice":
                    reply = replies[attempt]
                    messages.append({"role": "assistant", "content": reply})
                    return {"messages": messages, "completed": True, "final_response": reply}
                if attempt == "free_stop":
                    self.stream("Partial local reply.")
                    assert streaming.cancel_stream(stream_id)
                    return {"messages": messages, "interrupted": True}
                if attempt == "free_with_history":
                    reply = "Here is your local reply."
                    messages.append({"role": "assistant", "content": reply})
                    return {"messages": messages, "completed": True, "final_response": reply}
                if local_success:
                    fail, succeed = {
                        "local_success": ("grep -q x index.html", "pytest"),
                        "cargo_rerun": ("cargo test", "cargo test -q"),
                        "npm_probe": ("npm run env", "npm test"),
                        "npm_color_rerun": ("npm test", "npm --color=false test"),
                        "npm_no_color_rerun": ("npm test", "npm test --no-color"),
                        "npm_run_script_rerun": ("npm test", "npm run-script test"),
                    }[attempt]
                    for step, command, code in [("probe", fail, 1), ("test", succeed, 0)]:
                        self.tool_start_callback(step, "terminal", {"command": command})
                        self.tool_complete_callback(step, "terminal", {"command": command}, {"exit_code": code})
                    messages.append({"role": "assistant", "content": "All 12 passed. No tests failed."})
                    return {"messages": messages, "completed": True, "final_response": "All 12 passed. No tests failed."}
                if checks_on_fast:
                    return {"messages": messages, "completed": True, "final_response": replies["instructions_only"]}
                if failed_checks:
                    args = {"command": {
                        "failed_checks": "pytest",
                        "npm_workspaces_failure": "npm --workspaces test",
                        "npm_run_script_failure": "npm run-script test",
                        "pnpm_failure": "pnpm test",
                        "subdirectory_failure": "cd web && npm run build && npm test",
                    }[attempt]}
                    self.tool_start_callback("test-step", "terminal", args)
                    self.tool_complete_callback("test-step", "terminal", args,
                                                {"exit_code": 1, "output": "2 failed"})
                    return {"messages": messages, "completed": True, "final_response": "Build complete, but 2 tests failed."}
                if attempt in replies:
                    return {"messages": messages, "completed": True, "final_response": replies[attempt]}
                self.tool_start_callback("first-read", "read_file", {"path": "brief.txt"})
                self.tool_complete_callback("first-read", "read_file", {"path": "brief.txt"}, "UNIQUE_RESULT")
                for n in range(3):
                    self.tool_start_callback(f"tool-{n}", "read_file", {"path": "index.html"})
                return {"messages": messages, "interrupted": True}
            if attempt in ("loop", "repeated_ids"):
                assert "UNIQUE_RESULT" in kwargs["user_message"]
                assert kwargs["persist_user_message"] == prompt
            raw = json.dumps({"model": self.model, "messages": messages}).encode()
            with urlopen(Request(
                self.kwargs["base_url"] + "/chat/completions", data=raw,
                headers={"Authorization": "Bearer " + self.kwargs["api_key"]},
            ), timeout=2) as response:
                answer = json.load(response)["choices"][0]["message"]
            if fast_partial:
                partial_result = {"partial": True} if attempt == "fast_partial" else {"status": "partial"}
                if attempt == "fast_partial":
                    messages.append({"role": "assistant", "content": "<h1>"})
                return {**partial_result, "messages": messages, "final_response": "<h1>Home</h1>"}
            if fast_refusal:
                reply = "Sorry, I'm unable to build this." if attempt == "fast_apologetic_refusal" else "I can't build that."
                return {"messages": messages, "completed": attempt != "fast_incomplete_refusal", "final_response": reply}
            if checks_on_fast or failed_checks:
                cmd = {"command": {
                    "pnpm_failure": "pnpm run test",
                    "npm_workspaces_failure": "npm test --workspaces",
                    "npm_run_script_failure": "npm test",
                    "subdirectory_failure": "cd web && npm run build --quiet && npm test",
                }.get(attempt, "pytest -q")}
                self.tool_start_callback("check-" + self.model, "terminal", cmd)
                self.tool_complete_callback("check-" + self.model, "terminal", cmd,
                                            {"exit_code": int(exhausted or (checks_on_fast and self.model == "fast"))})
                if checks_on_fast:
                    if self.model == "fast":
                        return {"messages": messages, "completed": True, "final_response": "Finished building."}
                    assert "Finished building." in kwargs["user_message"]
            if self.model == "fast" and repeat_ids_on_fast:
                for n in range(3):
                    self.tool_start_callback(f"tool-{n}", "read_file", {"path": "index.html"})
                return {"messages": messages, "interrupted": True}
            self.write_page()
            messages.append(answer)
            return {"messages": messages, "completed": True, "final_response": answer["content"]}

        def write_page(self):
            args = {"path": "index.html", "content": "<h1>Home</h1>"}
            self.tool_start_callback("write", "write_file", args)
            self.tool_complete_callback("write", "write_file", args, {"bytes_written": 13})

        def interrupt(self, _message):
            pass

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: StubAgent)
    decisions = [] if free or local_success or attachments else [(200, {"to": "gpt-6-luna", "rung": "fast"})]
    if climbs:
        decisions.append((200, {"to": "gpt-6.2-sol", "rung": "builder"}))
    with accounts_stub(decisions) as (origin, calls):
        try:
            streaming._run_agent_streaming(
                session.session_id, prompt, session.model, session.workspace, stream_id,
                model_provider=session.model_provider, desktop_help=None if free else make_help(
                    monkeypatch, origin, policy_headers(cap="fast") if fast_refusal or fast_partial else None,
                ),
                attachments=attachments,
            )
        finally:
            SESSION_AGENT_CACHE.pop(session.session_id, None)
    if free:
        assert calls == []
        persisted = json.loads((tmp_path / f"{session.session_id}.json").read_text())
        assert persisted["estimated_cost"] == pytest.approx(0.125)
        for row in persisted["messages"]:
            assert "_desktopRunId" not in row
            assert "paid_help_cents" not in row
        if attempt in {"free_with_history", "free_stop"}:
            costs = [payload.get("usage", payload)["estimated_cost"]
                     for event, payload in q.queue if event == "metering"]
            assert costs and costs == [0.125] * len(costs)
        if attempt == "free_stop":
            assert any(event == "cancel" for event, _ in q.queue)
        elif attempt == "free_with_history":
            done = next(payload for event, payload in q.queue if event == "done")
            assert done["usage"]["estimated_cost"] is None
        else:
            assert any(event in {"error", "apperror"} for event, _ in q.queue)
        return
    for event, payload in q.queue:
        if event == "metering":
            usage = payload.get("usage", payload)
            assert usage["estimated_cost"] in (0, 0.0125, 0.025)
    if attachments:
        assert calls == []
        if attempt == "explicit_photo":
            assert used == []
            assert any("Choose vision" in str(payload) for _, payload in q.queue)
        else:
            assert used == ["vision"]
        return
    if local_success:
        if attempt != "unrelated_chat":
            assert any(event == "done" for event, _ in q.queue)
        assert used == ["coding:7b"]
        assert calls == []
        persisted = json.loads((tmp_path / f"{session.session_id}.json").read_text())
        assert (persisted["estimated_cost"] or 0) == 0
        return
    assert used == ([] if runtime_lost else ["coding:7b"]) + ["fast"] + (["builder"] if climbs else [])
    expected = {"runtime_lost": "unreachable", "refused_build": "refused",
                "instructions_only": "truncated", "apologetic_refusal": "truncated",
                "fast_refusal": "refused",
                "failed_checks": "truncated", "checks_on_fast": "truncated", "exhausted_checks": "truncated",
                "read_then_instructions": "truncated", "save_instructions": "truncated",
                "pnpm_failure": "truncated", "subdirectory_failure": "truncated",
                "copy_instructions": "truncated", "npm_workspaces_failure": "truncated",
                "npm_run_script_failure": "truncated", "unbuilt_claim": "truncated", "markup_only": "truncated"}
    assert [call[0] for call in calls] == [
        "/v1/machines/next-model", "/v1/machines/model",
    ] * (2 if climbs else 1)
    assert calls[0][2]["outcome"] == ("refused" if fast_refusal or fast_partial else expected.get(attempt, "tool_error"))
    if checks_on_fast:
        assert calls[2][2]["outcome"] == "truncated"
    persisted = json.loads((tmp_path / f"{session.session_id}.json").read_text())
    assert persisted["model"] == "coding:7b"
    assert persisted["model_provider"] == "custom:ollama"
    assert persisted["estimated_cost"] == pytest.approx(0.025 if climbs else 0.0125)
    if fast_refusal or fast_partial:
        assert all(event != "done" for event, _ in q.queue)
        errors = [payload for event, payload in q.queue if event == "apperror"]
        assert len(errors) == 1
        assert "desktop_build_incomplete" in str(errors[0])
        assert "KeyError" not in str(errors[0])
        assert persisted["messages"][-1]["paid_help_cents"] == pytest.approx(1.25)
        if fast_partial:
            draft = "<h1>Home</h1>"
            assert sum(row.get("content") == draft for row in persisted["messages"]) == 1
            assert draft in str(errors[0])
        return
    if exhausted:
        assert all(event != "done" for event, _ in q.queue)
        assert any("still failing" in str(payload) for _, payload in q.queue)
        assert "still failing" in persisted["messages"][-1]["content"]
        assert persisted["messages"][-1]["paid_help_cents"] == pytest.approx(2.5)
        return
    done, = [payload for event, payload in q.queue if event == "done"]
    assert done["usage"]["estimated_cost"] == pytest.approx(persisted["estimated_cost"])
    assert done["usage"]["paid_help_receipt_pending"] is False
    assert [m["content"] for m in persisted["messages"] if m["role"] == "user"] == [prompt]
    assert persisted["messages"][-1]["_desktopRunId"] == stream_id
    assert persisted["messages"][-1]["paid_help_model"] == ("Fast, Builder" if climbs else "Fast")
    assert "taking over" in persisted["messages"][-1]["escalation_notes"][0]
    assert "relevant file content" in persisted["messages"][-1]["escalation_notes"][0]


@pytest.mark.parametrize("result", [
    {"status": "cancelled", "messages": []},
    {"state": "interrupted"},
    {"status": "partial", "state": "cancelled"},
    {"cancelled": True},
    {"canceled": True},
    {"interrupted": True},
])
def test_terminal_cancel_never_requests_paid_help(monkeypatch, result):
    with accounts_stub([]) as (origin, requests):
        helper = make_help(monkeypatch, origin)
        assert finish(helper, lambda: result, lambda *_: pytest.fail("Paid dispatch")) == result
        assert requests == []


def test_desktop_discovery_normalizes_configured_api_suffix(monkeypatch):
    from api import amelia_bots

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(amelia_bots, "_local_candidates", lambda: [
        ("lmstudio", "http://127.0.0.1:1234"),
        ("other", "http://127.0.0.1:1234"),
    ])
    monkeypatch.setattr(amelia_bots, "_configured_base_url", lambda name:
                        "http://127.0.0.1:1234/v1/" if name == "lmstudio" else None)
    calls = []

    def probe(base):
        calls.append(base)
        return ["local-model"]

    monkeypatch.setattr(amelia_bots, "_probe_openai_compat", probe)
    assert amelia_bots.discover_local_models() == [
        {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234", "models": ["local-model"]},
    ]
    assert calls == ["http://127.0.0.1:1234"]


def test_model_slug_alone_does_not_consent_to_paid_help(monkeypatch):
    with accounts_stub([(200, {"to": "", "ask": "Go ahead?"})]) as (origin, requests):
        helper = make_help(monkeypatch, origin, body={"turn_model": "gpt-6-luna"})
        assert helper.choose("coding:7b", "Build it", "empty", Event()) is None
        assert "consented" not in requests[0][2]
        assert helper.receipt()["paid_help_cents"] == 0


def test_unenforceable_approved_budget_keeps_work_local(monkeypatch):
    with accounts_stub([(200, {"to": "gpt-6-luna", "rung": "fast"})]) as (origin, requests):
        helper = make_help(monkeypatch, origin, body={"turn_model": "gpt-6-luna", "turn_budget_cents": 1})
        finish(helper, lambda: {"completed": False}, lambda *_: pytest.fail("Paid dispatch"))
        assert requests == []
        assert helper.receipt()["paid_help_cents"] == 0


def test_receipt_only_names_models_with_confirmed_charges(monkeypatch):
    with accounts_stub([(200, {"to": "gpt-6-luna", "rung": "fast"}),
                        (200, {"to": "gpt-6.2-sol", "rung": "builder"})]) as (origin, _):
        helper = make_help(monkeypatch, origin)

        def paid(route, _):
            if route["model"] == "builder":
                return {"completed": False}
            request = Request(route["base_url"] + "/chat/completions",
                              data=b'{"model":"fast","messages":[]}',
                              headers={"Authorization": "Bearer " + route["api_key"]})
            with urlopen(request, timeout=2) as reply:
                assert reply.status == 200
            return {"completed": False}

        finish(helper, lambda: {"completed": False}, paid)
        assert helper.receipt()["paid_help_model"] == "Fast"
        assert helper.receipt()["paid_help_by_model"] == {"Fast": 1.25}


def test_successful_local_turn_has_explicit_zero_receipt(monkeypatch):
    helper = make_help(monkeypatch, "http://127.0.0.1:1")
    finish(helper, lambda: {"completed": True, "final_response": "Done"},
           lambda *_: pytest.fail("Paid dispatch"))
    assert helper.receipt()["paid_help_cents"] == 0
    assert helper.receipt()["paid_help_receipt_pending"] is False


def test_advertised_path_model_label_requires_an_unambiguous_route():
    from api.local_runtimes import resolve_desktop_route

    first = {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1",
             "models": [r"C:\models\reader.gguf"]}
    second = {"provider": "jan", "base_url": "http://127.0.0.1:1337/v1",
              "models": ["group/reader.gguf"]}
    assert resolve_desktop_route("reader.gguf", found=[first]) == (
        first["models"][0], "custom:lmstudio", first["base_url"],
    )
    assert resolve_desktop_route("reader.gguf", found=[first, second]) is None
    assert resolve_desktop_route("reader.gguf", "jan", found=[first, second])[0] == "group/reader.gguf"


def test_combined_images_that_cannot_fit_relay_stop_before_escalation():
    from threading import Event
    from api.desktop_paid_help import paid_help_message_fits, run_with_paid_help

    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 1_200_000}}
    assert paid_help_message_fits([image])
    result = run_with_paid_help(
        object(), Event(), "local-vision", "Read these photos", "session", "project",
        run_local=lambda: {"completed": False}, run_paid=None, notice=None,
        looped=lambda: False, tool_limit=lambda _: False, has_reply=lambda _: False,
        message=[image, image],
    )
    assert "Attach smaller copies or fewer files" in result["error"]


def test_continuation_keeps_end_of_bounded_tool_result():
    from api.desktop_paid_help import continued_tool_result

    result = continued_tool_result("brief.txt:" + "a" * 10_000 + "RESULT_END")
    assert len(result) <= 8192
    assert result.startswith("brief.txt:")
    assert result.endswith("RESULT_END")


def test_project_creation_can_retry_only_its_scoped_request(tmp_path, monkeypatch):
    from api.desktop_session import project_workspace
    from uuid import uuid4

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    request = str(uuid4())
    path = project_workspace("lost-reply", True, request_id=request)
    assert project_workspace("lost-reply", True, request_id=request) == path
    with pytest.raises(ValueError, match="already exists"):
        project_workspace("lost-reply", True, request_id=str(uuid4()))
    with pytest.raises(ValueError, match="already exists"):
        project_workspace("lost-reply", True)


def test_paid_help_announces_file_use_before_starting_engine(monkeypatch):
    from api.desktop_paid_help import run_with_paid_help


    seen = []
    with accounts_stub([(200, {"to": "gpt-6-luna", "rung": "fast"})]) as (origin, requests):
        helper = make_help(monkeypatch, origin)

        def run_paid(route, continuation):
            assert requests[0][0] == "/v1/machines/next-model"
            assert len(requests) == 1
            assert "Fast is taking over" in seen[0]
            assert "relevant file content" in seen[0]
            return {"completed": True, "final_response": "Finished"}

        result = run_with_paid_help(
            helper, Event(), "coding:7b", "Build", "session", "project",
            run_local=lambda: {"completed": False}, run_paid=run_paid, notice=seen.append,
            looped=lambda: False, tool_limit=lambda _: False, has_reply=lambda _: False,
        )
        assert result["completed"]


def test_late_receipt_updates_only_its_run_and_counts_once(monkeypatch):
    from types import SimpleNamespace
    from threading import Event

    from api import streaming

    prior = {"role": "assistant", "_desktopRunId": "old", "paid_help_cents": 0.25}
    successor = {"role": "assistant", "_desktopRunId": "new", "paid_help_cents": 2}
    saves = []
    session = SimpleNamespace(messages=[prior, successor], estimated_cost=0.0225,
                              save=lambda: saves.append(True))
    settled = Event()
    settled.set()
    receipt = {"paid_help_cents": 1.25, "paid_help_receipt_pending": False}
    help_turn = SimpleNamespace(_request_settled=settled, receipt=lambda: receipt)
    monkeypatch.setattr(streaming, "get_session", lambda _: session)
    streaming._settle_desktop_receipt("receipt-test", "old", help_turn)
    streaming._settle_desktop_receipt("receipt-test", "old", help_turn)
    assert session.estimated_cost == pytest.approx(0.0325)
    assert prior["paid_help_cents"] == 1.25
    assert prior["paid_help_receipt_pending"] is False
    assert successor["paid_help_cents"] == 2
    assert len(saves) == 1


def test_public_turn_cannot_dispatch_without_receipt_reconciliation(monkeypatch):
    from api import desktop_paid_help

    monkeypatch.setattr(
        desktop_paid_help, "request_paid_help",
        lambda *_: pytest.fail("Paid relay enabled without receipt reconciliation"),
    )
    assert desktop_paid_help.request_reconcilable_paid_help(policy_headers(), {}) is None


def test_free_stop_leaves_receipt_untouched():
    from types import SimpleNamespace

    from api.streaming import _apply_desktop_receipt

    row = {"role": "assistant", "content": "Stopped"}
    session = SimpleNamespace(messages=[row], estimated_cost=0.125)
    _apply_desktop_receipt(session, row, "free-stop", None)
    assert row == {"role": "assistant", "content": "Stopped"}
    assert session.estimated_cost == 0.125


def test_public_turn_cannot_dispatch_paid_help(monkeypatch):
    from types import SimpleNamespace

    from api import desktop_paid_help, local_runtimes, routes

    def paid_factory(*args):
        pytest.fail("The public desktop route accessed the paid-help factory")

    monkeypatch.setattr(desktop_paid_help, "request_reconcilable_paid_help", paid_factory)
    monkeypatch.setattr(desktop_paid_help, "request_paid_help", paid_factory)
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    session = SimpleNamespace(model="coding:7b", project_id="project")
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **_: None)
    monkeypatch.setattr(routes, "_get_or_materialize_session", lambda *_, **__: session)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")
    monkeypatch.setattr(routes, "_session_visible_to_active_profile", lambda *_: True)
    monkeypatch.setattr(routes, "_resolve_chat_workspace_with_recovery", lambda *_: "/project")
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda *_: (None, None, {}))
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _: False)
    monkeypatch.setattr(routes, "compression_recovery_payload_for_session", lambda _: None)
    monkeypatch.setattr(routes, "bad", lambda _, message, status=400: (status, message))
    monkeypatch.setattr(local_runtimes, "detect", lambda: [])
    starts = []
    def start(*_, **kwargs):
        starts.append(kwargs)
        return {"stream_id": "free"}

    monkeypatch.setattr(routes, "_start_run", start)
    monkeypatch.setattr(routes, "j", lambda _, payload, status=200: (status, payload))
    response = routes._handle_chat_start(
        SimpleNamespace(headers=policy_headers()),
        {"session_id": "test", "model": "coding:7b", "message": "Build a website"},
    )
    assert response == (400, "Choose a model installed on this computer and try again.")
    assert starts == []

    monkeypatch.setattr(local_runtimes, "detect", lambda: [{
        "provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "models": ["coding:7b"],
    }])
    response = routes._handle_chat_start(
        SimpleNamespace(headers=policy_headers()),
        {"session_id": "test", "model": "coding:7b", "message": "Build a website"},
    )
    assert response == (200, {"stream_id": "free"})
    assert len(starts) == 1
    assert starts[0]["model_provider"] == "custom:ollama"
    assert starts[0].get("desktop_help") is None


def test_desktop_receipt_moves_to_terminal_row_without_adding_cost_twice():
    from types import SimpleNamespace

    from api.streaming import _apply_desktop_receipt

    first, last = {}, {}
    session = SimpleNamespace(messages=[first, last], estimated_cost=0)
    receipt = {"paid_help_cents": 1.25, "paid_help_receipt_pending": False}
    _apply_desktop_receipt(session, first, "run", receipt)
    _apply_desktop_receipt(session, last, "run", receipt)
    _apply_desktop_receipt(session, last, "run", receipt)
    assert session.estimated_cost == pytest.approx(0.0125)
    assert "paid_help_cents" not in first
    assert last["paid_help_cents"] == 1.25


def test_desktop_check_keys_ignore_probes_and_match_successful_reruns():
    from api.streaming import _desktop_check_key

    assert _desktop_check_key("grep -q needle index.html") is None
    assert _desktop_check_key("pytest") == _desktop_check_key("python3 -m pytest -q")
    assert _desktop_check_key("pytest tests/a.py") != _desktop_check_key("pytest tests/b.py")


def test_desktop_build_checks_match_reruns_and_keep_the_target():
    from api.streaming import _desktop_check_key

    assert _desktop_check_key("npm run env") is None
    assert _desktop_check_key("cargo test") == _desktop_check_key("cargo test -q")
    assert _desktop_check_key("pnpm test") == _desktop_check_key("pnpm run test")
    assert _desktop_check_key("cd web && npm run build") == ("web", "npm", "build")
    assert _desktop_check_key("cd web && npm run build") != _desktop_check_key("npm run build")


def test_desktop_attachment_limits_include_decoder_constraints():
    from api.desktop_document_readers import desktop_attachment_limits

    limits = desktop_attachment_limits()
    assert limits["per_photo_pixels"] == 16_000_000
    assert limits["archive_entries"] == 250
    assert limits["archive_expanded_bytes"] == 24_000_000


def test_legacy_console_upload_uses_verified_local_conversation(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from api import upload

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(upload, "STATE_DIR", tmp_path)
    monkeypatch.setattr(upload, "j", lambda _, payload, status=200: (status, payload))
    seen = []
    monkeypatch.setattr(upload, "get_session", lambda session_id: seen.append(session_id) or object())
    monkeypatch.setattr(upload, "_reject_invisible_session", lambda *_: False)
    body = json.dumps({"name": "test.txt", "data": "dGVzdA==", "session": "console-id"}).encode()
    status, _ = upload._handle_upload_json(SimpleNamespace(rfile=BytesIO(body)), len(body))

    assert status == 200
    assert seen == ["console-id"]
    assert (upload._session_attachment_dir("console-id") / "test.txt").read_bytes() == b"test"


def test_archive_reader_rejects_the_first_entry_above_the_published_limit(tmp_path):
    from zipfile import ZipFile
    from api.desktop_document_readers import _chat_document, desktop_attachment_limits

    archive = tmp_path / "text.zip"
    limit = desktop_attachment_limits()["archive_entries"]
    with ZipFile(archive, "w") as output:
        for index in range(limit):
            output.writestr(f"{index}.txt", "hello")
    assert "hello" in _chat_document(archive, 100_000)

    with ZipFile(archive, "a") as output:
        output.writestr("extra.txt", "hello")
    with pytest.raises(OverflowError, match=f"{limit} entries"):
        _chat_document(archive, 100_000)


@pytest.mark.parametrize("pick", ["lmstudio:reader", "local:lmstudio:reader", "lmstudio/reader"])
def test_explicit_runtime_selection_keeps_duplicate_model_identity(pick):
    from api.local_runtimes import resolve_desktop_route

    runtimes = [
        {"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "models": ["reader"]},
        {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1", "models": ["reader"]},
    ]
    assert resolve_desktop_route(pick, found=runtimes) == (
        "reader", "custom:lmstudio", "http://127.0.0.1:1234/v1",
    )


def test_check_tracking_uses_operation_target_and_working_directory():
    from api.streaming import _desktop_check_key

    assert _desktop_check_key("pytest") == _desktop_check_key("pytest -vv")
    assert _desktop_check_key("tsc --version") is None
    assert _desktop_check_key("npm test", "web") != _desktop_check_key("npm test", "api")
    assert _desktop_check_key("cargo build")
    assert _desktop_check_key("npx vitest run")
    assert _desktop_check_key("npm run build && npm test")


@pytest.mark.parametrize("mime,raw", [
    ("image/jpeg", b"\xff\xd8\xff\xc0" + b"0" * 32 + b"\xff\xda\xff\xd9"),
    ("image/webp", b"RIFF\x0c\x00\x00\x00WEBP" + b"0" * 8),
])
def test_without_decoder_reject_images_with_unverified_dimensions(mime, raw):
    from api.streaming import _desktop_image_has_payload

    assert not _desktop_image_has_payload(raw, mime)

@pytest.mark.parametrize("prefix", ["llamafile", "llama.cpp", "llamacpp"])
def test_llama_aliases_keep_runtime_identity(prefix):
    from api.local_runtimes import resolve_desktop_route

    base = "http://127.0.0.1:8080/v1"
    runtimes = [
        {"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "models": ["reader"]},
        {"provider": "mlx", "base_url": base, "models": ["reader"]},
    ]
    assert resolve_desktop_route(f"{prefix}:reader", found=runtimes) == ("reader", "custom:mlx", base)


def test_compound_failure_clears_only_when_each_operation_passes():
    from api.streaming import _desktop_check_key, _record_desktop_check

    failures = {}
    _record_desktop_check(failures, _desktop_check_key("cd web && npm run build && npm test"), 1)
    assert failures
    _record_desktop_check(failures, _desktop_check_key("npm run build", "web"), 0)
    _record_desktop_check(failures, _desktop_check_key("npm test", "."), 0)
    assert failures
    _record_desktop_check(failures, _desktop_check_key("npm test", "./web"), 0)
    assert not failures
    assert _desktop_check_key("npm test") == _desktop_check_key("npm test", ".")


def test_desktop_attachment_header_overrides_filename_type():
    from api.streaming import _desktop_image_mime_from_header

    assert _desktop_image_mime_from_header(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert _desktop_image_mime_from_header(b"RIFF\x00\x00\x00\x00WAVE") == ""
    assert _desktop_image_mime_from_header(b"\x89PNG\r\n\x1a\n") == "image/png"


def test_desktop_health_limit_honors_upload_configuration(monkeypatch):
    from api import config
    from api.desktop_document_readers import desktop_attachment_limits

    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 1_048_576)
    assert desktop_attachment_limits()["per_file_bytes"] == 1_048_576


@pytest.mark.parametrize("transport", ["json", "multipart"])
def test_desktop_upload_formats_share_configured_file_limit(tmp_path, monkeypatch, transport):
    from base64 import b64encode
    from io import BytesIO
    from types import SimpleNamespace
    from api import config, upload

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 1_048_576)
    monkeypatch.setattr(upload, "STATE_DIR", tmp_path)
    monkeypatch.setattr(upload, "get_session", lambda _: object())
    monkeypatch.setattr(upload, "_reject_invisible_session", lambda *_: False)
    monkeypatch.setattr(upload, "j", lambda _, payload, status=200: (status, payload))

    for size, expected in [(1_048_576, 200), (1_048_577, 413)]:
        data = b"x" * size
        if transport == "json":
            content_type = "application/json"
            body = json.dumps({
                "name": "test.txt", "data": b64encode(data).decode(),
                "session": "storage-id", "session_id": "local-id",
            }).encode()
        else:
            content_type = "multipart/form-data; boundary=testboundary"
            body = (
                b'--testboundary\r\nContent-Disposition: form-data; name="session_id"\r\n\r\nlocal-id\r\n'
                b'--testboundary\r\nContent-Disposition: form-data; name="file"; filename="test.txt"\r\n\r\n'
                + data + b'\r\n--testboundary--\r\n'
            )
            monkeypatch.setattr(upload, "_upload_destination", lambda *_: tmp_path / "test.txt")
        handler = SimpleNamespace(
            rfile=BytesIO(body), headers={"Content-Type": content_type, "Content-Length": str(len(body))},
        )
        assert upload.handle_upload(handler)[0] == expected


@pytest.mark.parametrize("resolver", [
    "_resolve_chat_workspace_with_recovery", "_resolve_chat_workspace_for_regeneration",
])
def test_missing_desktop_project_does_not_switch_workspace(monkeypatch, tmp_path, resolver):
    from types import SimpleNamespace
    from api import routes

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(routes, "get_last_workspace", lambda: tmp_path)
    session = SimpleNamespace(project_id="project", workspace=str(tmp_path / "missing"))
    for requested in (None, str(tmp_path)):
        with pytest.raises(ValueError, match="Reopen the project"):
            getattr(routes, resolver)(session, requested)
    assert session.workspace == str(tmp_path / "missing")


def test_new_chat_cannot_rebind_a_missing_project(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from api import routes, workspace

    monkeypatch.setattr(workspace, "_home_path", lambda: tmp_path.resolve())
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    fallback = tmp_path / "other-project"
    fallback.mkdir()
    saved = str(tmp_path / "missing")
    previous = SimpleNamespace(project_id="project", workspace=saved)
    monkeypatch.setattr(routes, "get_session", lambda *args, **kwargs: previous)
    monkeypatch.setattr(routes, "get_last_workspace", lambda: fallback)
    body = {
        "project_id": "project",
        "workspace": saved,
        "workspace_inherited_from_prev_session": True,
    }
    with pytest.raises(ValueError, match="Reopen the project"):
        routes._resolve_new_session_workspace(body, "previous")
    previous.project_id = None
    assert routes._resolve_new_session_workspace(body, "previous") == str(fallback.resolve())


def test_desktop_files_cannot_rebind_a_missing_project(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from urllib.parse import urlsplit
    from api import models, routes

    saved = str(tmp_path / "missing")
    session = SimpleNamespace(project_id="project", workspace=saved, profile=None)
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(routes, "get_session", lambda _: session)
    monkeypatch.setattr(models, "get_session", lambda *args, **kwargs: session)
    monkeypatch.setattr(routes, "get_last_workspace", lambda: tmp_path)
    monkeypatch.setattr(models, "get_last_workspace", lambda: tmp_path)
    monkeypatch.setattr(routes, "bad", lambda _, message, status: (status, message))
    response = routes._handle_list_dir(None, urlsplit("/api/list?session_id=project&path=."))
    assert response[0] == 404
    assert "Reopen the project" in response[1]
    with pytest.raises(ValueError, match="Reopen the project"):
        models.get_session_for_file_ops("project")
    assert session.workspace == saved


def test_desktop_slash_tag_stays_on_selected_runtime():
    from api.local_runtimes import resolve_desktop_route

    found = [
        {"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "models": ["mlx/reader"]},
        {"provider": "mlx", "base_url": "http://127.0.0.1:8080/v1", "models": ["reader"]},
    ]
    assert resolve_desktop_route("mlx/reader", "ollama", found=found) == (
        "mlx/reader", "custom:ollama", found[0]["base_url"],
    )


def test_desktop_csv_prefix_is_not_a_bitmap():
    from api.streaming import _desktop_image_mime_from_header

    assert not _desktop_image_mime_from_header(b"BMW repair estimate,price\n")
    bmp = bytes.fromhex(
        "42 4d 3a 00 00 00 00 00 00 00 36 00 00 00"
        " 28 00 00 00 01 00 00 00 01 00 00 00"
    )
    assert _desktop_image_mime_from_header(bmp) == "image/bmp"


def test_desktop_checks_handle_setup_and_output_only_flags():
    from api.streaming import _desktop_check_key, _record_desktop_check

    failures = {}
    _record_desktop_check(failures, _desktop_check_key("npm ci && npm test"), 1)
    assert failures
    _record_desktop_check(failures, _desktop_check_key("npm test --silent"), 0)
    assert not failures
    assert _desktop_check_key("pytest -q") == _desktop_check_key("python -m pytest --disable-warnings")
    assert _desktop_check_key("npm test -- --silent") != _desktop_check_key("npm test")
    assert _desktop_check_key("npm -v test") is None
    assert _desktop_check_key("npm -s test") == _desktop_check_key("npm test")
    assert _desktop_check_key("npm test --loglevel=silent") == _desktop_check_key("npm test")
    assert _desktop_check_key("cd web&&npm test") == _desktop_check_key("cd web && npm test")
    assert _desktop_check_key("npm --silent test") == _desktop_check_key("npm test")
    _record_desktop_check(failures, _desktop_check_key("npm run build && cd web && npm test"), 1)
    _record_desktop_check(failures, _desktop_check_key("npm run build && npm test"), 0)
    assert failures
    _record_desktop_check(failures, _desktop_check_key("cd web && npm test"), 0)
    assert not failures


def test_desktop_preflight_uses_effective_file_limit(monkeypatch):
    from api import config, routes

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 1_048_576)
    assert "maxUploadBytes:1048576" in routes._render_index_shell_base()

@pytest.mark.parametrize("rerun", ["npm --loglevel silent test", "npm test --loglevel silent"])
def test_npm_output_level_does_not_change_check_identity(rerun):
    from api.streaming import _desktop_check_key, _record_desktop_check

    failures = {}
    _record_desktop_check(failures, _desktop_check_key("npm test", "web"), 1)
    _record_desktop_check(failures, _desktop_check_key(rerun, "web"), 0)
    assert not failures


def test_npm_prefix_and_workspace_are_kept_in_check_identity():
    from api.streaming import _desktop_check_key as key

    assert key("npm --prefix web test") == key("npm test", "web")
    assert key("npm --workspace app test") == key("npm test -w app")
    assert key("npm --workspace app test") != key("npm test")
    assert key("npm test -- --workspace app") != key("npm --workspace app test")
    assert key("npm test -- --help") == (".", "npm", "test", "--", "--help")


def test_paid_decision_without_note_keeps_partial_build_incomplete():
    from threading import Event
    from types import SimpleNamespace
    from api.desktop_paid_help import run_with_paid_help

    result = run_with_paid_help(
        SimpleNamespace(choose=lambda *_: None, notes=[]),
        Event(), "local", "Build three pages", "session", "project",
        run_local=lambda: {"status": "partial", "final_response": "Made one page."},
        run_paid=lambda *_: pytest.fail("Paid work was not authorized"),
        notice=lambda *_: pytest.fail("No takeover was authorized"),
        looped=lambda: False, tool_limit=lambda _: False, has_reply=lambda _: True,
    )
    assert result["_desktop_build_incomplete"] is True

def test_desktop_resolves_only_a_unique_omitted_ollama_default_tag():
    from api.local_runtimes import resolve_desktop_route

    name = "qwen4-35b-a3b-abliterated"
    model = f"orcarouter/{name}:latest"
    base = "http://127.0.0.1:11434/v1"
    runtime = {"provider": "ollama", "base_url": base, "models": [model]}
    for requested in (name, f"orcarouter/{name}"):
        assert resolve_desktop_route(requested, found=[runtime]) == (model, "custom:ollama", base)
    runtime["models"].append(f"another/{name}:latest")
    assert resolve_desktop_route(name, found=[runtime]) is None
    assert resolve_desktop_route(model, found=[runtime]) == (model, "custom:ollama", base)

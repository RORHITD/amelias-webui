"""Desktop-only boundaries with no model or production network calls."""
import pytest

from api import amelia_bots, amelia_escalation, local_runtimes, routes, streaming


def test_title_helpers_never_dispatch_from_desktop(monkeypatch):
    monkeypatch.setenv("AMELIA_DESKTOP", "1")

    def unexpected():
        pytest.fail("title helper attempted to resolve a remote provider")

    monkeypatch.setattr(streaming, "_get_aux_title_config", unexpected)
    assert streaming.generate_title_raw_via_aux("Private prompt", "Answer") == (None, "local_summary")
    assert streaming.generate_title_raw_via_agent(object(), "Private prompt", "Answer") == (None, "local_summary")


def test_desktop_bot_selector_does_not_read_cloud_keys(monkeypatch):
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setattr(amelia_bots, "get_chosen_model_override", lambda: None)
    monkeypatch.setattr(amelia_bots, "_ollama_loaded_models", lambda _: set())
    monkeypatch.setattr(amelia_bots, "discover_local_models", lambda: [
        {"provider": "ollama", "base_url": "http://127.0.0.1:11434/v1", "models": ["dolphin3:8b"]}
    ])
    monkeypatch.setattr(amelia_bots, "_own_api_key", lambda: pytest.fail("looked up a cloud key"))
    with pytest.raises(amelia_bots.NoLocalModelError):
        amelia_bots.choose_model_endpoint("balanced", None)
    assert amelia_bots.choose_model_endpoint("balanced", "dolphin3:8b")["api_key"] is None


def test_desktop_dispatch_rejects_cloud_proxy_and_legacy_paths(monkeypatch):
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    assert not amelia_escalation.is_local_turn("ollama", "http://localhost:11434/v1", "gpt-oss:120b-cloud")
    monkeypatch.setattr(routes, "bad", lambda handler, message, status: status)
    assert routes._handle_chat_sync(None, {"attachments": ["photo.png"]}) == 409
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _: True)
    assert routes._start_chat_stream_for_session(
        None, msg="From a wakeup", workspace=".", model="local"
    )["_status"] == 409


def test_wait_for_an_eligible_default_after_discovering_optional_model():
    runtime = {"name": "Ollama", "base_url": "http://localhost:11434/v1", "pick": None}
    assert local_runtimes.plan({}, [runtime], can_run=False) is None
    runtime["pick"] = "qwen3:8b"
    assert local_runtimes.plan({}, [runtime], can_run=False)["model"]["default"] == "qwen3:8b"


def test_desktop_delivers_generic_and_extensionless_images(tmp_path, monkeypatch):
    import base64

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.setenv("HERMES_WEBUI_ATTACHMENT_DIR", str(tmp_path / "attachments"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgAB"
        "SK+kcQAAAABJRU5ErkJggg=="
    )
    for name, mime in [("photo.png", "application/octet-stream"), ("capture", "image/png")]:
        path = workspace / name
        path.write_bytes(png)
        parts = streaming._build_native_multimodal_message(
            "", "Describe the photo", [{"path": str(path), "mime": mime}],
            str(workspace), session_id="one",
        )
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
        path.write_bytes(b"not an image")
        with pytest.raises(ValueError, match=name):
            streaming._build_native_multimodal_message(
                "", "Describe the photo", [{"path": str(path), "mime": mime}],
                str(workspace), session_id="one",
            )


def test_desktop_extracts_office_and_zip_without_optional_parsers(tmp_path, monkeypatch):
    from zipfile import ZipFile
    from api.upload import _session_attachment_dir

    monkeypatch.setenv("HERMES_WEBUI_ATTACHMENT_DIR", str(tmp_path / "attachments"))
    inbox = _session_attachment_dir("one")
    inbox.mkdir(parents=True)
    document = inbox / "brief.docx"
    with ZipFile(document, "w") as archive:
        archive.writestr("word/document.xml", "<document><p>Make it blue</p></document>")
    source = inbox / "code.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr("project/app.py", "print('hello')")
    content = streaming._desktop_attachment_text([{"path": str(document)}, {"path": str(source)}], "one")
    assert "Make it blue" in content
    assert "print('hello')" in content

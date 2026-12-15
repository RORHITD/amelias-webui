"""The desktop app's server registers this computer's model runtimes by itself.

See api/local_runtimes.py for why. These drive the pure planning rules, the
probe's filters, and one end-to-end write through the server's own config code
against a stand-in Ollama on 127.0.0.1.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import api.amelia_bots as bots
import api.local_runtimes as lr


def _rt(provider="ollama", models=("qwen3:30b",), loaded=(), base="http://127.0.0.1:11434/v1"):
    from api.amelia_bots import select_model

    models = list(models)
    return {
        "provider": provider,
        "name": lr._LABELS[provider],
        "base_url": base,
        "models": models,
        "loaded": list(loaded),
        "pick": select_model(models, loaded=set(loaded)),
    }


# ── planning ────────────────────────────────────────────────────────────────

def test_a_fresh_install_gets_its_local_runtime_and_a_default_it_can_run():
    new = lr.plan({}, [_rt()], can_run=False)
    assert new["custom_providers"] == [{"name": "Ollama", "base_url": "http://127.0.0.1:11434/v1"}]
    assert new["model"] == {"provider": "custom", "base_url": "http://127.0.0.1:11434/v1", "default": "qwen3:30b"}


def test_a_setup_that_works_keeps_its_default_and_only_gains_the_local_models():
    cfg = {"model": {"provider": "openrouter", "default": "anthropic/claude-sonnet-4.6"}}
    new = lr.plan(cfg, [_rt()], can_run=True)
    assert new["model"] == cfg["model"]
    assert new["custom_providers"][0]["name"] == "Ollama"


def test_a_config_that_already_names_a_local_server_is_never_touched():
    assert lr.plan({"model": {"provider": "custom", "base_url": "http://localhost:1234/v1"}}, [_rt()], can_run=False) is None
    assert lr.plan({"custom_providers": [{"name": "mac-mlx", "base_url": "http://127.0.0.1:8080/v1"}]}, [_rt()], can_run=False) is None


def test_a_remote_custom_provider_does_not_count_as_local():
    cfg = {"custom_providers": [{"name": "gpu-box", "base_url": "http://100.86.83.64:8440/v1"}]}
    new = lr.plan(cfg, [_rt()], can_run=True)
    assert [cp["name"] for cp in new["custom_providers"]] == ["gpu-box", "Ollama"]


def test_nothing_found_means_nothing_written():
    assert lr.plan({}, [], can_run=False) is None


def test_a_loaded_model_on_any_runtime_wins_the_default():
    ollama = _rt("ollama", ["qwen3:30b"])
    lms = _rt("lmstudio", ["gemma-3-12b"], loaded=["gemma-3-12b"], base="http://127.0.0.1:1234/v1")
    new = lr.plan({}, [ollama, lms], can_run=False)
    assert new["model"]["default"] == "gemma-3-12b"
    assert new["model"]["base_url"] == "http://127.0.0.1:1234/v1"


def test_the_old_api_key_does_not_ride_along_to_a_local_server():
    new = lr.plan({"model": {"provider": "openrouter", "api_key": "sk-x", "default": "x"}}, [_rt()], can_run=False)
    assert "api_key" not in new["model"]


def test_the_engines_own_openrouter_template_is_not_a_working_setup(monkeypatch):
    # What a fresh engine install writes (seen on a real fresh install,
    # 2026-12-14): provider auto, base_url OpenRouter, no key anywhere.
    import api.providers as providers

    fresh = {"model": {"default": "anthropic/claude-opus-4.6", "provider": "auto",
                       "base_url": "https://openrouter.ai/api/v1"}}
    monkeypatch.setattr(providers, "provider_has_usable_credential", lambda p, **k: False)
    assert lr.default_can_run(fresh) is False
    monkeypatch.setattr(providers, "provider_has_usable_credential", lambda p, **k: p == "openrouter")
    assert lr.default_can_run(fresh) is True, "with an OpenRouter key it does run"
    # A custom endpoint somebody set up stays theirs.
    assert lr.default_can_run({"model": {"provider": "custom", "base_url": "http://gpu.lan:8000/v1"}}) is True


def test_only_the_desktop_app_turns_this_on(monkeypatch):
    monkeypatch.delenv("AMELIA_DESKTOP", raising=False)
    assert not lr.enabled()
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    assert lr.enabled()
    monkeypatch.setenv("HERMES_WEBUI_NO_LOCAL_AUTOCONFIG", "1")
    assert not lr.enabled()


# ── the probe ───────────────────────────────────────────────────────────────

def test_models_that_only_relay_to_the_cloud_are_not_local():
    assert bots.runs_elsewhere("gpt-oss:120b-cloud")
    assert bots.runs_elsewhere("qwen3-coder:480b-cloud")
    assert bots.runs_elsewhere("glm-4.6:cloud")
    assert bots.runs_elsewhere("x", {"remote_host": "https://ollama.com:443"})
    assert bots.runs_elsewhere("gpt-4o", {"engine": "openai"})
    assert not bots.runs_elsewhere("llama3.2-3b-instruct", {"engine": "llama-cpp"})
    assert not bots.runs_elsewhere("qwen3:30b")
    assert not bots.runs_elsewhere("cloudy-model:7b")


@pytest.mark.parametrize(
    "raw, want",
    [
        ("", None),
        ("0.0.0.0", "http://127.0.0.1:11434"),
        ("0.0.0.0:11500", "http://127.0.0.1:11500"),
        ("localhost", "http://localhost:11434"),
        ("http://localhost:80", "http://localhost:80"),
        ("http://localhost", "http://localhost:80"),
        ("http://10.0.0.5:11434", None),
        ("gpu.example.com", None),
        ("http:@evil.example/://127.0.0.1:11434", None),
        ("http://user@127.0.0.1:11434", None),
        ("file:///etc/passwd", None),
    ],
)
def test_ollama_host_is_honoured_only_on_this_computer(monkeypatch, raw, want):
    monkeypatch.setenv("OLLAMA_HOST", raw)
    assert bots._ollama_host_base() == want


class _Runtime(BaseHTTPRequestHandler):
    tags = {"data": []}

    def do_GET(self):  # noqa: N802
        if self.path == "/v1/models":
            body = json.dumps(self.tags).encode()
            self.send_response(200)
        elif self.path == "/api/ps":
            body = b'{"models":[]}'
            self.send_response(200)
        else:
            body = b"{}"
            self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def own_config(tmp_path, monkeypatch):
    """A config.yaml of the test's own, and the suite's restored afterwards —
    including the models cache, which otherwise hands the next test this
    test's provider list."""
    import api.config as cfgmod

    path = tmp_path / "config.yaml"
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(path))
    yield path
    monkeypatch.undo()
    cfgmod.reload_config()
    cfgmod.invalidate_models_cache()


@pytest.fixture
def stand_in_ollama(monkeypatch):
    _Runtime.tags = {"data": [
        {"id": "qwen3:30b"}, {"id": "nomic-embed-text:latest"}, {"id": "gpt-oss:120b-cloud"},
    ]}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Runtime)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(bots, "_LOCAL_CANDIDATES", (("ollama", origin),))
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.setattr(bots, "_configured_base_url", lambda pid: None)
    yield origin
    srv.shutdown()


def test_detect_reports_chat_models_on_this_computer_only(stand_in_ollama):
    found = lr.detect()
    assert len(found) == 1
    assert found[0]["base_url"] == stand_in_ollama + "/v1"
    assert found[0]["models"] == ["qwen3:30b"], "no embedding model, no cloud relay"
    assert found[0]["pick"] == "qwen3:30b"


# ── end to end through the server's own config code ────────────────────────

def test_a_fresh_install_can_route_a_build_to_ollama(stand_in_ollama, own_config, tmp_path, monkeypatch):
    import api.config as cfgmod

    path = own_config
    path.write_text("model:\n  default: anthropic/claude-opus-4.6\n  provider: auto\n")
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.delenv("HERMES_WEBUI_NO_LOCAL_AUTOCONFIG", raising=False)
    monkeypatch.setattr(lr, "default_can_run", lambda data: False)  # no key on a fresh install
    # get_available_models() starts the background watcher in the desktop
    # app; a test must not leave one running for the rest of the suite.
    monkeypatch.setattr(lr, "start_watcher_safely", lambda: None)
    cfgmod.reload_config()

    assert lr.ensure_local_models() is True
    assert (tmp_path / "config.yaml.before-local-models").read_text().startswith("model:")
    written = cfgmod._load_yaml_config_file(path)
    assert written["model"]["provider"] == "custom"
    assert written["model"]["default"] == "qwen3:30b"
    assert written["custom_providers"] == [{"name": "Ollama", "base_url": stand_in_ollama + "/v1"}]

    # The server's own routing sends the default to Ollama, keyless.
    model, provider, base_url = cfgmod.resolve_model_provider("qwen3:30b")
    assert model == "qwen3:30b"
    assert str(provider).startswith("custom")
    assert base_url == stand_in_ollama + "/v1"

    # And its model list shows what Ollama serves.
    groups = cfgmod.get_available_models(force_refresh=True).get("groups") or []
    ids = [m.get("id") for g in groups for m in (g.get("models") or [])]
    assert any(str(i).endswith("qwen3:30b") for i in ids), groups

    # Second time: already configured, nothing changes.
    before = path.read_text()
    assert lr.ensure_local_models() is False
    assert path.read_text() == before


def test_nothing_is_written_outside_the_desktop_app(stand_in_ollama, own_config, tmp_path, monkeypatch):
    path = own_config
    path.write_text("model:\n  provider: auto\n")
    monkeypatch.delenv("AMELIA_DESKTOP", raising=False)
    assert lr.ensure_local_models() is False
    assert path.read_text() == "model:\n  provider: auto\n"
    assert not (tmp_path / "config.yaml.before-local-models").exists()


# ── review findings, 2026-12-14 ────────────────────────────────────────────

def test_a_working_setup_is_never_judged_unable_to_run(monkeypatch):
    import api.providers as providers

    monkeypatch.setattr(providers, "provider_has_usable_credential", lambda p, **k: False)
    # Custom endpoint on OpenRouter with its own inline key.
    assert lr.default_can_run({"model": {"provider": "custom", "api_key": "sk-or-x",
                                         "base_url": "https://openrouter.ai/api/v1"}}) is True
    # Auto, but an inline key.
    assert lr.default_can_run({"model": {"provider": "auto", "api_key": "sk-x",
                                         "base_url": "https://openrouter.ai/api/v1"}}) is True
    # A named provider is a choice (keyless LM Studio, OAuth providers, ...).
    for p in ("lmstudio", "ollama", "copilot", "openai-codex", "custom"):
        assert lr.default_can_run({"model": {"provider": p, "default": "x"}}) is True, p


def test_a_local_server_named_under_providers_counts_as_configured():
    cfg = {"model": {"provider": "lmstudio", "default": "x"},
           "providers": {"lmstudio": {"base_url": "http://127.0.0.1:1234/v1"}}}
    assert lr.local_provider_configured(cfg)
    assert lr.plan(cfg, [_rt()], can_run=False) is None


def test_nothing_is_written_when_nothing_would_change():
    cfg = {"model": {"provider": "openrouter"},
           "custom_providers": [{"name": "Ollama", "base_url": "http://192.168.1.5:11434/v1"}]}
    assert lr.plan(cfg, [_rt()], can_run=True) is None


def test_a_runtime_on_another_machine_is_not_registered(monkeypatch):
    monkeypatch.setattr(bots, "discover_local_models", lambda: [
        {"provider": "ollama", "base_url": "http://192.168.1.5:11434", "models": ["qwen3:30b"]},
    ])
    assert lr.detect() == []


def test_credentials_are_never_checked_under_the_config_lock(stand_in_ollama, own_config, monkeypatch):
    # The lock is not reentrant and a credential lookup can reload config:
    # checking under it would hang the server for good.
    import api.config as cfgmod

    own_config.write_text("model:\n  provider: auto\n")
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.delenv("HERMES_WEBUI_NO_LOCAL_AUTOCONFIG", raising=False)
    monkeypatch.setattr(lr, "start_watcher_safely", lambda: None)
    held = []

    def can_run(data):
        free = cfgmod._cfg_lock.acquire(blocking=False)
        if free:
            cfgmod._cfg_lock.release()
        held.append(not free)
        return False

    monkeypatch.setattr(lr, "default_can_run", can_run)
    assert lr.ensure_local_models() is True
    assert held == [False]


def test_an_env_reference_stays_a_reference_on_disk(stand_in_ollama, own_config, monkeypatch):
    own_config.write_text("model:\n  provider: auto\n  api_key: ${SOME_KEY_FOR_TEST}\n")
    monkeypatch.setenv("SOME_KEY_FOR_TEST", "sk-secret-value")
    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    monkeypatch.delenv("HERMES_WEBUI_NO_LOCAL_AUTOCONFIG", raising=False)
    monkeypatch.setattr(lr, "start_watcher_safely", lambda: None)
    assert lr.ensure_local_models() is True  # gains the local provider only
    text = own_config.read_text()
    assert "${SOME_KEY_FOR_TEST}" in text and "sk-secret-value" not in text
    assert "provider: auto" in text, "a setup with a key keeps its default"


def test_a_model_name_with_paths_and_symbols_is_written_as_data(own_config):
    # 2026-12-14: the API accepts local names with spaces, paths, backslashes
    # and & ( ) *. Here a name only ever lands in config.yaml through the YAML
    # dumper, and must come back exactly as it went in.
    import api.config as cfgmod

    weird = r"C:\models\My Model (Q4) & more*.gguf"
    new = lr.plan({}, [_rt("lmstudio", [weird], base="http://127.0.0.1:1234/v1")], can_run=False)
    cfgmod._save_yaml_config_file(own_config, new)
    back = cfgmod._load_yaml_config_file_raw(own_config)
    assert back["model"]["default"] == weird
    assert back["custom_providers"] == [{"name": "LM Studio", "base_url": "http://127.0.0.1:1234/v1"}]


def test_desktop_optional_model_requires_explicit_choice(monkeypatch):
    from api.amelia_bots import select_model

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    optional = "dolphin3:8b"
    assert select_model([optional], loaded={optional}) is None
    assert select_model([optional, "qwen3:8b"], loaded={optional}) == "qwen3:8b"
    assert select_model([optional], override=optional) == optional


def test_desktop_discovery_never_probes_remote_provider(monkeypatch):
    from api import amelia_bots as bots

    remote = "https://models.example.invalid"
    monkeypatch.setattr(bots, "_local_candidates", lambda: [("ollama", "http://127.0.0.1:11434")])
    monkeypatch.setattr(bots, "_configured_base_url", lambda _: remote)
    probes = []
    monkeypatch.setattr(bots, "_probe_openai_compat", lambda base: probes.append(base) or ["demo:8b"])

    monkeypatch.setenv("AMELIA_DESKTOP", "1")
    assert bots.discover_local_models() == []
    assert probes == []

    monkeypatch.delenv("AMELIA_DESKTOP")
    assert bots.discover_local_models()[0]["models"] == ["demo:8b"]
    assert probes == [remote]


def test_desktop_models_reply_marks_discovered_groups_free(monkeypatch):
    from api import config

    monkeypatch.setattr(config, "get_effective_default_model", lambda: "demo:8b")
    monkeypatch.setattr(lr, "start_watcher_safely", lambda: None)
    monkeypatch.setattr(lr, "detect", lambda: [
        {"name": "Ollama", "provider": "ollama", "models": ["demo:8b"]},
    ])
    assert lr.desktop_models_reply() == {
        "default_model": "demo:8b",
        "groups": [{
            "provider": "Ollama", "provider_id": "ollama", "free": True,
            "models": [{"id": "demo:8b", "label": "demo:8b"}],
        }],
    }


def test_desktop_execution_requires_live_model_inventory(monkeypatch):
    probes = []
    monkeypatch.setattr(bots, "_probe_openai_compat", lambda base: probes.append(base) or ["installed:8b"])

    assert not lr.verified_desktop_model("ollama", "https://models.example.invalid", "installed:8b")
    assert probes == []
    assert not lr.verified_desktop_model("ollama", "http://127.0.0.1:11434/v1", "stale:8b")
    assert lr.verified_desktop_model("ollama", "http://127.0.0.1:11434/v1", "installed:8b")
    assert probes == ["http://127.0.0.1:11434"] * 2


def test_lm_studio_vision_requires_an_exact_installed_model(monkeypatch):
    from io import BytesIO

    from api import amelia_bots, local_runtimes

    class Inventory:
        def open(self, request, timeout):
            assert request.full_url == "http://127.0.0.1:1234/api/v1/models"
            assert request.get_method() == "GET"
            return BytesIO(b'{"models":[{"key":"model/photo","type":"llm",'
                           b'"capabilities":{"vision":true}}]}')

    monkeypatch.delenv("AMELIA_VISION_MODELS", raising=False)
    monkeypatch.setattr(amelia_bots, "_local_model_opener", Inventory())
    provider, base = "custom:lmstudio", "http://127.0.0.1:1234/v1"
    assert local_runtimes.desktop_vision_model(("model/photo", provider, base))
    assert not local_runtimes.desktop_vision_model(("photo", provider, base))


@pytest.mark.parametrize("alias,vision,expected", [
    ("local/reader", True, True),
    ("other", True, False),
    ("local/reader", False, False),
    ("local/reader", None, False),
])
def test_port_8080_vision_uses_the_selected_models_properties(monkeypatch, alias, vision, expected):
    import io
    import json
    from api import amelia_bots, local_runtimes

    def open_props(request, *, timeout):
        assert request.full_url == "http://127.0.0.1:8080/props?model=local%2Freader&autoload=false"
        return io.BytesIO(json.dumps({"model_alias": alias, "modalities": {"vision": vision}}).encode())

    monkeypatch.delenv("AMELIA_VISION_MODELS", raising=False)
    monkeypatch.setattr(amelia_bots._local_model_opener, "open", open_props)
    assert local_runtimes.desktop_vision_model(
        ("local/reader", "custom:mlx", "http://127.0.0.1:8080/v1")
    ) is expected

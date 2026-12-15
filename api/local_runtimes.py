"""The models on this computer, registered with Hermes by themselves.

Why this exists
---------------
The desktop app (Amelia's Agent) runs this server so a person's phone can build
on their own computer, for free, with Ollama or LM Studio. Hermes only routes
to a local model server that config.yaml names, and a fresh install names none:
the engine installer's setup wizard never runs (there is no terminal), so the
config has no provider at all. The result was a computer whose models the phone
could list (the desktop connector finds them by itself) but whose builds failed,
because this server had nowhere to send them.

What it does
------------
When the desktop app started this server (AMELIA_DESKTOP=1) and config.yaml names
no model server on this computer, every local runtime that answers is added as
a keyless custom provider (Ollama, LM Studio, llama.cpp/mlx on 8080, Jan; the
same list and the same probe as the bot runner, api/amelia_bots.py). Their
models are then listed live from each runtime's /v1/models, so a model pulled
later shows up without touching config again.

The default model is changed only when the configured one cannot run: no
provider, or a provider with no usable credential. Then the best local chat
model becomes the default (amelia_bots.select_model's policy: loaded first,
then a mainstream mid-size instruct model; embedding models and models a
runtime only relays to the cloud are never picked). A setup that already works
keeps its default; a config that already names a local model server is never
touched at all.

Before the first change the original file is copied to
config.yaml.before-local-models. HERMES_WEBUI_NO_LOCAL_AUTOCONFIG=1 turns all of
this off.
"""

from __future__ import annotations

import logging
import json
import os
import re
import shutil
import threading
import time
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_LABELS = {
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
    "mlx": "Local model server",
    "jan": "Jan",
}

# Providers whose credential means the configured default can already run.
_COMMON_PROVIDERS = ("openrouter", "openai", "anthropic", "nous", "gemini", "openai-codex")

_lock = threading.Lock()
_watcher_started = False


def enabled() -> bool:
    """Only for the desktop app's own server, and never when turned off."""
    if str(os.environ.get("HERMES_WEBUI_NO_LOCAL_AUTOCONFIG") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    return str(os.environ.get("AMELIA_DESKTOP") or "").strip() == "1"


def _is_loopback(url: object) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    try:
        host = (urlsplit(text if "://" in text else f"http://{text}").hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def local_provider_configured(config_data: dict) -> bool:
    """Does config.yaml already name a model server on this computer — as the
    model's base_url, a custom provider, or a provider entry (providers:)?"""
    if not isinstance(config_data, dict):
        return False
    model = config_data.get("model")
    if isinstance(model, dict) and _is_loopback(model.get("base_url")):
        return True
    providers = config_data.get("custom_providers")
    if isinstance(providers, list):
        for cp in providers:
            if isinstance(cp, dict) and _is_loopback(cp.get("base_url")):
                return True
    named = config_data.get("providers")
    if isinstance(named, dict):
        for entry in named.values():
            if isinstance(entry, dict) and _is_loopback(entry.get("base_url")):
                return True
    return False


# Hosts of the cloud providers whose doors a config can point base_url at.
_CLOUD_HOSTS = {
    "openrouter.ai": "openrouter",
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "gemini",
    "inference-api.nousresearch.com": "nous",
}


def _cloud_provider_for(base_url: str) -> str | None:
    try:
        host = (urlsplit(base_url if "://" in base_url else f"https://{base_url}").hostname or "").lower()
    except ValueError:
        return None
    for known, provider in _CLOUD_HOSTS.items():
        if host == known or host.endswith("." + known):
            return provider
    return None


def default_can_run(config_data: dict) -> bool:
    """Can the configured default model run as things stand?

    Deliberately narrow: the answer is "no" ONLY for the engine's untouched
    fresh-install shape — provider auto (or unset), at most the template's
    base_url on a known cloud host, no api_key anywhere in the model section,
    and no credential for any common cloud provider. Everything else — a
    named provider (lmstudio, custom, copilot, ...), an inline key, a custom
    endpoint, anything this module does not understand — is treated as a
    working choice that keeps its default.

    May read credentials (which can read config), so callers must NOT hold
    api.config._cfg_lock: it is not reentrant.
    """
    model = config_data.get("model") if isinstance(config_data, dict) else None
    if model is None:
        model = {}
    if not isinstance(model, dict):
        return True
    provider = str(model.get("provider") or "").strip().lower()
    if provider not in ("", "auto"):
        return True
    if str(model.get("api_key") or "").strip():
        return True
    base_url = str(model.get("base_url") or "").strip()
    if base_url and _cloud_provider_for(base_url) is None:
        return True  # an endpoint somebody configured on purpose
    try:
        from api.providers import provider_has_usable_credential
    except Exception:
        return True
    try:
        return any(provider_has_usable_credential(p) for p in _COMMON_PROVIDERS)
    except Exception:
        return True


def detect() -> list[dict]:
    """Every local runtime that answers with at least one chat model:
    [{provider, name, base_url (OpenAI-compatible, ending /v1), models, pick}]."""
    from api.amelia_bots import _ollama_loaded_models, cannot_chat, discover_local_models, select_model

    found: list[dict] = []
    for entry in discover_local_models():
        models = [m for m in entry.get("models") or [] if m and not cannot_chat(m)]
        if not models:
            continue
        origin = str(entry.get("base_url") or "").rstrip("/").removesuffix("/v1")
        if not _is_loopback(origin):
            # A runtime configured on another machine is not "the models on
            # this computer" and is never registered as such.
            continue
        loaded = _ollama_loaded_models(origin) if entry.get("provider") == "ollama" else set()
        found.append({
            "provider": entry.get("provider"),
            "name": _LABELS.get(str(entry.get("provider")), str(entry.get("provider") or "Local")),
            "base_url": origin + "/v1",
            "models": models,
            "loaded": sorted(loaded),
            "pick": select_model(models, loaded=loaded),
        })
    return found


def resolve_desktop_route(model, provider=None, *, preferred_url=None, found=None):
    """Resolve an installed tag as a whole and keep its runtime identity."""
    from api.amelia_bots import runs_elsewhere

    name = str(model or "").strip().removeprefix("local:")
    hint = str(provider or "").strip().lower()
    if name.startswith("@") and ":" in name:
        prefix, name = name[1:].split(":", 1)
        if prefix == "custom" and ":" in name:
            custom_runtime, name = name.split(":", 1)
            prefix = f"custom:{custom_runtime}"
        hint = prefix.lower()
    hint = hint.removeprefix("custom:").replace("-", "").replace(".", "")
    if hint in {"llamacpp", "llamafile"}:
        hint = "mlx"
    if hint in {"", "auto", "default", "custom", "local"}:
        hint = None
    if not name or runs_elsewhere(name):
        return None
    runtimes = [
        runtime for runtime in (detect() if found is None else found)
        if (not hint or runtime["provider"] == hint)
        and _is_loopback(runtime["base_url"])
    ]
    preferred = str(preferred_url or "").rstrip("/")
    exact = [runtime for runtime in runtimes if name in runtime["models"]]
    if exact:
        runtime = next((option for option in exact if option["base_url"] == preferred), exact[0])
        return name, f'custom:{runtime["provider"]}', runtime["base_url"]

    if not hint and not str(model or "").startswith("@"):
        prefix = re.match(r"^(ollama|lm-?studio|llamafile|llama\.cpp|llamacpp|vllm|mlx)[:/](.+)$", name, re.I)
        if prefix:
            return resolve_desktop_route(
                prefix[2], prefix[1], preferred_url=preferred_url, found=runtimes,
            )

    aliases = [
        (model_id, f'custom:{runtime["provider"]}', runtime["base_url"])
        for runtime in runtimes for model_id in runtime["models"]
        if _desktop_model_label(model_id) == name
        or (
            runtime["provider"] == "ollama"
            and model_id.endswith(":latest")
            and name in (model_id.removesuffix(":latest"), _desktop_model_label(model_id.removesuffix(":latest")))
        )
    ]
    unique = list(dict.fromkeys(aliases))
    return unique[0] if len(unique) == 1 else None


def _desktop_model_label(model_id):
    parts = model_id.replace(chr(92), "/").split("/")
    label = parts[-1]
    if re.fullmatch(r"[0-9]+bit", label.strip().lower()) and len(parts) > 1 and parts[-2].strip():
        label = parts[-2]
    return label.strip()[:80].strip()


def desktop_vision_model(route):
    """Read the installed model's declared capability at its own local runtime."""
    from urllib.parse import urlencode
    from urllib.request import Request
    from api.amelia_bots import _local_model_opener

    name, provider, base = route
    if not _is_loopback(base):
        return False
    declared = {name.strip() for name in os.environ.get("AMELIA_VISION_MODELS", "").split(",")}
    if name in declared:
        return True
    if provider == "custom:lmstudio":
        req = Request(base.removesuffix("/v1") + "/api/v1/models")
    elif provider == "custom:mlx":
        query = urlencode({"model": name, "autoload": "false"})
        req = Request(base.removesuffix("/v1") + "/props?" + query)
    elif provider == "custom:ollama":
        req = Request(
            base.removesuffix("/v1") + "/api/show",
            data=json.dumps({"model": name}).encode(),
            headers={"Content-Type": "application/json"},
        )
    else:
        return False
    try:
        with _local_model_opener.open(req, timeout=2) as response:
            info = json.loads(response.read(2_000_000))
        if provider == "custom:lmstudio":
            return any(
                isinstance(model, dict) and model.get("key") == name and model.get("type") == "llm"
                and isinstance(model.get("capabilities"), dict)
                and model["capabilities"].get("vision") is True
                for model in info.get("models", [])
            )
        if provider == "custom:mlx":
            modalities = info.get("modalities")
            return info.get("model_alias") == name and isinstance(modalities, dict) and modalities.get("vision") is True
        caps = info.get("capabilities")
        return isinstance(caps, list) and "vision" in caps and "completion" in caps
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def verified_desktop_model(provider: str, base_url: str, model: str) -> bool:
    """Check the exact runtime and model before dispatching desktop work."""
    from api.amelia_bots import _probe_openai_compat
    from api.amelia_escalation import is_local_turn

    if not is_local_turn(provider, base_url, model):
        return False
    base = base_url.rstrip("/").removesuffix("/v1")
    return model in (_probe_openai_compat(base) or [])


def desktop_models_reply() -> dict:
    """Only advertise models that answered on this computer."""
    from api.config import get_effective_default_model

    start_watcher_safely()
    return {
        "default_model": get_effective_default_model(),
        "groups": [
            {
                "provider": runtime["name"],
                "provider_id": runtime["provider"],
                "free": True,
                "models": [{"id": name, "label": name} for name in runtime["models"]],
            }
            for runtime in detect()
        ],
    }


def best_pick(found: list[dict]) -> tuple[dict, str] | None:
    """The runtime and model a fresh install should build with: one already
    loaded if any runtime has one, else the first runtime's best model."""
    for rt in found:
        if rt.get("pick") and rt["pick"] in (rt.get("loaded") or []):
            return rt, rt["pick"]
    for rt in found:
        if rt.get("pick"):
            return rt, rt["pick"]
    return None


def plan(config_data: dict, found: list[dict], *, can_run: bool) -> dict | None:
    """The config to write, or None when nothing should change. Pure."""
    if not found or local_provider_configured(config_data):
        return None
    if not can_run and not best_pick(found):
        # Keep discovery running until a usable automatic default exists.
        return None
    new = dict(config_data or {})
    providers = list(new.get("custom_providers") or []) if isinstance(new.get("custom_providers"), list) else []
    names = {str(cp.get("name") or "").strip().lower() for cp in providers if isinstance(cp, dict)}
    added = False
    for rt in found:
        if rt["name"].lower() in names:
            continue
        providers.append({"name": rt["name"], "base_url": rt["base_url"]})
        added = True
    switched = False
    if not can_run:
        chosen = best_pick(found)
        if chosen:
            rt, model_id = chosen
            model = dict(new.get("model") or {}) if isinstance(new.get("model"), dict) else {}
            # Settings that belonged to the template's cloud model, not this one.
            # (and a cloud key must never be sent to a local server).
            for stale in ("context_length", "api_mode", "api_key"):
                model.pop(stale, None)
            model["provider"] = "custom"
            model["base_url"] = rt["base_url"]
            model["default"] = model_id
            new["model"] = model
            switched = True
    if not added and not switched:
        return None
    new["custom_providers"] = providers
    return new


def ensure_local_models() -> bool:
    """Register this computer's runtimes if config.yaml names none. True when
    config.yaml was changed.

    Everything that can read config (credential checks) or the network runs
    BEFORE api.config._cfg_lock is taken; under the lock the file is only
    re-read, compared and written. The raw (un-expanded) YAML is what is read
    and written, so a ${VAR} reference stays a reference on disk.
    """
    if not enabled():
        return False
    from api import config as cfgmod

    path = cfgmod._get_config_path()
    try:
        snapshot = cfgmod._load_yaml_config_file_raw(path) if path.exists() else {}
    except Exception:
        logger.debug("local runtimes: could not read %s", path, exc_info=True)
        return False
    if local_provider_configured(snapshot):
        return False
    found = detect()
    if not found:
        return False
    new = plan(snapshot, found, can_run=default_can_run(snapshot))
    if new is None:
        return False
    with _lock:
        with cfgmod._cfg_lock:
            current = cfgmod._load_yaml_config_file_raw(path) if path.exists() else {}
            if current != snapshot:
                return False  # changed underneath us; decide again next time
            backup = path.with_name(path.name + ".before-local-models")
            if path.exists() and not backup.exists():
                shutil.copy2(path, backup)
            path.parent.mkdir(parents=True, exist_ok=True)
            cfgmod._save_yaml_config_file(path, new)
        cfgmod.reload_config()
        try:
            cfgmod.invalidate_models_cache()
        except Exception:
            pass
    names = ", ".join(rt["name"] for rt in found)
    print(f"[local-models] registered {names} for builds on this computer", flush=True)
    return True


def start_watcher(interval: float = 60.0) -> None:
    """Check now, then every `interval` seconds until a local model server is
    configured — so Ollama started after this server is picked up within a
    minute, and a computer with nothing installed costs one probe a minute."""
    global _watcher_started
    if not enabled():
        return
    with _lock:
        if _watcher_started:
            return
        _watcher_started = True

    def loop() -> None:
        from api import config as cfgmod

        while enabled():
            try:
                ensure_local_models()
                path = cfgmod._get_config_path()
                if path.exists() and local_provider_configured(cfgmod._load_yaml_config_file_raw(path)):
                    return
            except Exception:
                logger.debug("local runtimes watcher", exc_info=True)
            time.sleep(interval)

    threading.Thread(target=loop, name="local-runtimes", daemon=True).start()


def start_watcher_safely() -> None:
    """server.py's one-line hook: start the watcher, never fail startup."""
    try:
        start_watcher()
    except Exception as exc:  # noqa: BLE001
        print(f"[!!] WARNING: local model detection failed to start: {exc}", flush=True)

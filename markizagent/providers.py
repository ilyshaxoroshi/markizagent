"""Model discovery: live endpoint models + synchronization with OpenCode."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Base URLs for providers that OpenCode exposes only through auth.json.
KNOWN_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "xai": "https://api.x.ai/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta/openai",
    "opencode": "https://opencode.ai/inference/openai/v1",
    "ollama": "http://localhost:11434/v1",
    "lmstudio": "http://localhost:1234/v1",
}

# OpenCode Zen's limited-time free coding models. They use the OpenCode
# account key from auth.json, so no separate MarkizAgent key is needed.
OPENCODE_FREE_BASE = "https://opencode.ai/inference/openai/v1"
DEFAULT_FREE_MODEL = "big-pickle"
FREE_MODELS: tuple[tuple[str, str], ...] = (
    (DEFAULT_FREE_MODEL, "Big Pickle"),
    ("deepseek-v4.1-flash-free", "DeepSeek V4.1 Flash Free"),
    ("mimo-v2.6-flash-free", "MiMo V2.6 Flash Free"),
    ("nemotron-3.5-lightning-free", "Nemotron 3.5 Lightning Free"),
    ("nemotron-3.5-super-vl-free", "Nemotron 3.5 Super VL Free"),
    ("tidepool-alpha-free", "Tidepool Alpha Free"),
    ("seaglass-alpha-free", "Seaglass Alpha Free"),
    ("iceman-free", "Iceman Free"),
    ("flint-40b-free", "Flint 40B Free"),
    ("hy4-flash-free", "Hy4 Flash Free"),
)

_HOME = Path.home()
_PREFERRED_CONFIGS = [
    _HOME / ".config" / "opencode" / "opencode.json",
    _HOME / ".config" / "opencode" / "opencode.jsonc",
    _HOME / ".config" / "opencode" / "config.json",
]
_AUTH_FILES = [
    _HOME / ".local" / "share" / "opencode" / "auth.json",
    Path(os.environ.get("APPDATA", "")) / "opencode" / "auth.json",
    Path(os.environ.get("LOCALAPPDATA", "")) / "opencode" / "auth.json",
]


@dataclass(frozen=True)
class Choice:
    """A selectable model together with the endpoint it belongs to."""

    model: str
    label: str
    provider: str = "endpoint"
    base_url: str | None = None
    api_key: str | None = None
    source: str = "live"  # live | opencode | manual
    provider_id: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return ((self.base_url or "").lower(), self.model.lower())

    @property
    def search_blob(self) -> str:
        return f"{self.label} {self.model} {self.provider}".lower()


# ── tolerant JSON loader (handles // comments and trailing commas) ──────────
def _strip_jsonc(text: str) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    for attempt in (raw, _strip_jsonc(raw)):
        try:
            data = json.loads(attempt)
        except json.JSONDecodeError:
            continue
        return data if isinstance(data, dict) else None
    return None


# ── OpenCode discovery ──────────────────────────────────────────────────────
def _config_paths() -> list[Path]:
    paths: list[Path] = []
    env_path = os.environ.get("OPENCODE_CONFIG")
    if env_path:
        paths.append(Path(env_path).expanduser())
    cwd = Path.cwd()
    paths += [cwd / "opencode.json", cwd / "opencode.jsonc", cwd / ".opencode" / "opencode.json"]
    paths += _PREFERRED_CONFIGS
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved not in seen and path.is_file():
            seen.add(resolved)
            unique.append(path)
    return unique


def _load_auth() -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for path in _AUTH_FILES:
        if not path.is_file():
            continue
        data = _read_json(path) or {}
        for provider_id, value in data.items():
            if isinstance(value, dict) and provider_id not in merged:
                merged[provider_id] = value
    return merged


def _load_opencode_documents() -> list[dict[str, Any]]:
    docs = []
    for path in _config_paths():
        doc = _read_json(path)
        if doc:
            docs.append(doc)
    return docs


def provider_credentials(provider_id: str) -> dict[str, str | None] | None:
    """Resolve base URL / key / name for an OpenCode provider id."""
    auth = _load_auth()
    for doc in _load_opencode_documents():
        providers = doc.get("provider") or {}
        conf = providers.get(provider_id)
        if not isinstance(conf, dict):
            continue
        options = conf.get("options") or {}
        base = options.get("baseURL") or options.get("baseUrl") or options.get("base_url")
        key = options.get("apiKey") or options.get("api_key")
        key = key or (auth.get(provider_id) or {}).get("key")
        return {
            "base_url": base or KNOWN_BASE_URLS.get(provider_id),
            "api_key": key,
            "name": conf.get("name") or provider_id,
        }
    if provider_id in auth:
        return {
            "base_url": KNOWN_BASE_URLS.get(provider_id),
            "api_key": auth[provider_id].get("key"),
            "name": provider_id,
        }
    return None


def free_choices() -> list[Choice]:
    """Curated OpenCode Zen free models, using the existing OpenCode account key."""
    if os.environ.get("OPENCODE_DISABLE_FREE_MODELS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return []
    creds = provider_credentials("opencode") or {}
    key = str(creds.get("api_key") or "").strip()
    if not key:
        return []
    return [
        Choice(
            model=model_id,
            label=label,
            provider="OpenCode Free",
            base_url=OPENCODE_FREE_BASE,
            api_key=key,
            source="free",
            provider_id="opencode",
        )
        for model_id, label in FREE_MODELS
    ]


def load_opencode_choices() -> list[Choice]:
    """Collect every model declared in OpenCode's config files."""
    auth = _load_auth()
    docs = _load_opencode_documents()
    disabled: set[str] = set()
    for doc in docs:
        for name in doc.get("disabled_providers") or []:
            disabled.add(str(name))

    choices: list[Choice] = []
    seen: set[tuple[str, str]] = set()

    # Free OpenCode models go first so they are easy to find and become the
    # first-run default when no paid provider has been chosen yet.
    if "opencode" not in disabled:
        for choice in free_choices():
            if choice.key not in seen:
                seen.add(choice.key)
                choices.append(choice)

    for doc in docs:
        providers = doc.get("provider") or {}
        if not isinstance(providers, dict):
            continue
        for provider_id, conf in providers.items():
            if provider_id in disabled or not isinstance(conf, dict):
                continue
            options = conf.get("options") or {}
            base = options.get("baseURL") or options.get("baseUrl") or options.get("base_url")
            base = base or KNOWN_BASE_URLS.get(provider_id)
            if not base:
                continue
            key = options.get("apiKey") or options.get("api_key")
            key = key or (auth.get(provider_id) or {}).get("key")
            provider_name = conf.get("name") or provider_id

            models = conf.get("models") or {}
            if not isinstance(models, dict):
                continue
            for model_id, meta in models.items():
                label = meta.get("name") if isinstance(meta, dict) else None
                choice = Choice(
                    model=str(model_id),
                    label=str(label or model_id),
                    provider=str(provider_name),
                    base_url=base,
                    api_key=key,
                    source="opencode",
                    provider_id=provider_id,
                )
                if choice.key in seen:
                    continue
                seen.add(choice.key)
                choices.append(choice)

    # Providers that only exist in auth.json, with a known OpenAI-compatible URL.
    for provider_id, conf in auth.items():
        if provider_id in disabled or provider_id not in KNOWN_BASE_URLS:
            continue
        if any(c.provider_id == provider_id for c in choices):
            continue
        choice = Choice(
            model="",
            label=provider_id,
            provider=provider_id,
            base_url=KNOWN_BASE_URLS[provider_id],
            api_key=conf.get("key"),
            source="opencode",
            provider_id=provider_id,
        )
        if choice.key not in seen:
            seen.add(choice.key)
            choices.append(choice)

    free_order = {model: index for index, (model, _label) in enumerate(FREE_MODELS)}

    def sort_key(choice: Choice) -> tuple[str, int, int, str]:
        if choice.source == "free":
            return ("", 0, free_order.get(choice.model, 999), choice.label.lower())
        return (choice.provider.lower(), 1, 0, choice.label.lower())

    choices.sort(key=sort_key)
    return choices


# ── live endpoint models ────────────────────────────────────────────────────
async def fetch_endpoint_models(
    base_url: str | None,
    api_key: str | None,
    provider_name: str = "endpoint",
    timeout: float = 20.0,
) -> list[Choice]:
    """Ask an OpenAI-compatible endpoint for its model list."""
    try:
        from openai import AsyncOpenAI
    except ImportError:  # Termux/minimal installs: stdlib fallback client
        from .httpclient import FallbackClient as AsyncOpenAI

    client = AsyncOpenAI(
        api_key=api_key or "not-needed",
        base_url=base_url,
        timeout=timeout,
        max_retries=0,
    )
    page = await client.models.list()
    data = getattr(page, "data", None) or []
    choices = []
    for item in data:
        model_id = getattr(item, "id", None)
        if not model_id:
            continue
        choices.append(
            Choice(
                model=str(model_id),
                label=str(model_id),
                provider=provider_name,
                base_url=base_url,
                api_key=api_key,
                source="live",
            )
        )
    await client.close()
    choices.sort(key=lambda c: c.label.lower())
    return choices

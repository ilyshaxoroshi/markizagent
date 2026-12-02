"""Provider presets and locally saved API keys."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .providers import Choice

ACCOUNTS_PATH = Path.home() / ".markizagent" / "accounts.json"


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    name: str
    base_url: str
    models: tuple[str, ...] = ()
    needs_key: bool = True


PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        "deepseek",
        "DeepSeek",
        "https://api.deepseek.com/v1",
        ("deepseek-chat", "deepseek-reasoner", "deepseek-flash"),
    ),
    ProviderPreset(
        "openai",
        "OpenAI",
        "https://api.openai.com/v1",
        ("gpt-4o-mini", "gpt-4o", "gpt-4.1", "o3", "o4-mini"),
    ),
    ProviderPreset(
        "openrouter",
        "OpenRouter",
        "https://openrouter.ai/api/v1",
        ("openrouter/auto",),
    ),
    ProviderPreset(
        "groq",
        "Groq",
        "https://api.groq.com/openai/v1",
        ("llama-3.3-70b-versatile", "qwen-2.5-32b"),
    ),
    ProviderPreset(
        "mistral",
        "Mistral",
        "https://api.mistral.ai/v1",
        ("mistral-large-latest", "codestral-latest"),
    ),
    ProviderPreset(
        "google",
        "Google Gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        ("gemini-2.5-pro", "gemini-2.5-flash"),
    ),
    ProviderPreset(
        "xai",
        "xAI",
        "https://api.x.ai/v1",
        ("grok-3", "grok-2-latest"),
    ),
    ProviderPreset(
        "ollama",
        "Ollama",
        "http://localhost:11434/v1",
        ("qwen2.5-coder",),
        needs_key=False,
    ),
    ProviderPreset(
        "lmstudio",
        "LM Studio",
        "http://localhost:1234/v1",
        ("local-model",),
        needs_key=False,
    ),
)

PRESET_BY_ID = {preset.id: preset for preset in PRESETS}
PRESET_BY_BASE = {preset.base_url.rstrip("/"): preset for preset in PRESETS}


def _normalize_base(base_url: str | None) -> str:
    return (base_url or "").strip().rstrip("/").lower()


def load_accounts() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    providers = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(providers, dict):
        return {}
    return {
        str(provider_id): value
        for provider_id, value in providers.items()
        if isinstance(value, dict)
    }


def save_accounts(accounts: dict[str, dict[str, Any]]) -> None:
    try:
        ACCOUNTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        ACCOUNTS_PATH.write_text(
            json.dumps({"providers": accounts}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def save_account(
    provider_id: str,
    name: str,
    base_url: str,
    api_key: str,
    model: str,
) -> None:
    accounts = load_accounts()
    accounts[provider_id] = {
        "name": name,
        "base_url": base_url.strip(),
        "api_key": api_key.strip(),
        "model": model.strip(),
    }
    save_accounts(accounts)


def remove_account(provider_id: str) -> None:
    accounts = load_accounts()
    if provider_id in accounts:
        del accounts[provider_id]
        save_accounts(accounts)


def account_for_base(base_url: str | None) -> dict[str, Any] | None:
    wanted = _normalize_base(base_url)
    if not wanted:
        return None
    for provider_id, account in load_accounts().items():
        if _normalize_base(account.get("base_url")) == wanted:
            return {"id": provider_id, **account}
    return None


def account_choices() -> list[Choice]:
    """Models of providers whose keys were added via F3."""
    choices: list[Choice] = []
    for provider_id, account in load_accounts().items():
        preset = PRESET_BY_ID.get(provider_id)
        name = str(account.get("name") or (preset.name if preset else provider_id))
        base = str(account.get("base_url") or (preset.base_url if preset else "")).strip()
        if not base:
            continue
        key = str(account.get("api_key") or "")
        models = list(preset.models) if preset else []
        saved_model = str(account.get("model") or "").strip()
        if saved_model and saved_model not in models:
            models.insert(0, saved_model)
        for model in models:
            choices.append(
                Choice(
                    model=model,
                    label=model,
                    provider=name,
                    base_url=base,
                    api_key=key,
                    source="account",
                    provider_id=provider_id,
                )
            )
    return choices


def builtin_choices() -> list[Choice]:
    """Official provider presets, so providers like DeepSeek are always visible."""
    accounts = load_accounts()
    choices: list[Choice] = []
    for preset in PRESETS:
        if preset.id in accounts or not preset.models:
            continue
        for model in preset.models:
            choices.append(
                Choice(
                    model=model,
                    label=model,
                    provider=preset.name,
                    base_url=preset.base_url,
                    api_key=None,
                    source="builtin",
                    provider_id=preset.id,
                )
            )
    return choices

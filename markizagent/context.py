"""Model context-window metadata, token estimation, and price metadata.

The catalogue comes from https://models.dev/api.json and is cached under
``~/.markizagent``.  A small static fallback table keeps the UI useful when the
network is unavailable or the catalogue has not been downloaded yet.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

CATALOG_URL = "https://models.dev/api.json"
USER_AGENT = "MarkizAgent/1.8.0"
CATALOG_TTL = 24 * 60 * 60  # 24 hours
CATALOG_PATH = Path.home() / ".markizagent" / "models.dev.json"
META_PATH = Path.home() / ".markizagent" / "models.dev.meta.json"

_CHARS_PER_TOKEN = 3.6
_COST_KEYS = ("input", "output", "cache_read", "cache_write")
_LOCK = threading.RLock()


# ── catalogue storage ───────────────────────────────────────────────────────
def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def catalog_age() -> float | None:
    """Return the catalogue age in seconds, or ``None`` if it is missing."""
    if not CATALOG_PATH.is_file():
        return None
    try:
        meta = json.loads(META_PATH.read_text(encoding="utf-8"))
        fetched_at = float(meta.get("fetched_at"))
    except (OSError, ValueError, TypeError, AttributeError):
        try:
            fetched_at = CATALOG_PATH.stat().st_mtime
        except OSError:
            return None
    return max(0.0, time.time() - fetched_at)


def load_catalog() -> dict:
    """Load the cached models.dev catalogue (empty dict when unavailable)."""
    try:
        data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def refresh_catalog(force: bool = False) -> bool:
    """Download models.dev metadata, keeping a fresh cache unless forced.

    Returns ``True`` when a usable catalogue is available afterwards.  Network
    and JSON failures are deliberately silent and return ``False``.
    """
    with _LOCK:
        age = catalog_age()
        if not force and age is not None and age < CATALOG_TTL:
            return True
        try:
            request = urllib.request.Request(
                CATALOG_URL,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or not data:
                return False

            _atomic_write(
                CATALOG_PATH,
                json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            )
            _atomic_write(
                META_PATH,
                json.dumps(
                    {
                        "fetched_at": time.time(),
                        "url": CATALOG_URL,
                        "providers": len(data),
                    }
                ),
            )
            return True
        except Exception:
            return False


# ── provider / model matching ───────────────────────────────────────────────
_PROVIDER_ALIASES = {
    "openai": {"openai"},
    "deepseek": {"deepseek"},
    "google": {"google", "gemini", "google-vertex", "google-ai"},
    "gemini": {"google", "gemini", "google-vertex", "google-ai"},
    "openrouter": {"openrouter"},
    "groq": {"groq"},
    "mistral": {"mistral"},
    "xai": {"xai"},
    "ollama": {"ollama"},
    "lmstudio": {"lmstudio"},
}

_HOST_ALIASES = (
    ("api.openai.com", ("openai",)),
    ("api.deepseek.com", ("deepseek",)),
    ("deepseek.com", ("deepseek",)),
    ("generativelanguage.googleapis.com", ("google", "gemini")),
    ("ai.google.dev", ("google", "gemini")),
    ("openrouter.ai", ("openrouter",)),
    ("api.groq.com", ("groq",)),
    ("api.mistral.ai", ("mistral",)),
    ("api.x.ai", ("xai",)),
    ("11434", ("ollama",)),
    ("1234", ("lmstudio",)),
)


def _normalize_model(model: str | None) -> str:
    name = str(model or "").strip().lower()
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    return name


def _provider_matches(provider_key: str, targets: set[str]) -> bool:
    key = provider_key.lower()
    for target in targets:
        if key == target:
            return True
        if key.startswith(target + "-") or key.startswith(target + "_"):
            return True
        if target.startswith(key + "-") or target.startswith(key + "_"):
            return True
    return False


def _preferred_providers(
    catalog: dict,
    base_url: str | None,
    provider_id: str | None,
) -> set[str]:
    targets: set[str] = set()
    if provider_id:
        pid = provider_id.strip().lower()
        if pid:
            targets.add(pid)
            targets.update(_PROVIDER_ALIASES.get(pid, ()))
            for part in re.split(r"[/:_-]", pid):
                if part in _PROVIDER_ALIASES:
                    targets.add(part)
                    targets.update(_PROVIDER_ALIASES[part])

    if base_url:
        value = base_url.strip()
        parsed = urlsplit(value if "://" in value else "https://" + value)
        host = (parsed.hostname or "").lower()
        netloc = (parsed.netloc or "").lower()
        probe = host + " " + netloc
        for fragment, aliases in _HOST_ALIASES:
            if fragment in probe:
                targets.update(aliases)

    if not targets:
        return set()
    return {key for key in catalog if _provider_matches(str(key), targets)}


def _iter_model_infos(
    catalog: dict,
    model: str,
    providers: set[str] | None,
    normalized: bool,
) -> Iterator[tuple[str, str, dict]]:
    target = str(model or "").strip().lower()
    wanted = _normalize_model(model)
    for provider_key, provider in catalog.items():
        if providers is not None and provider_key not in providers:
            continue
        if not isinstance(provider, dict):
            continue
        models = provider.get("models")
        if not isinstance(models, dict):
            continue
        for model_key, info in models.items():
            if not isinstance(info, dict):
                continue
            candidate = str(model_key).strip().lower()
            if normalized:
                if _normalize_model(candidate) != wanted:
                    continue
            elif candidate != target:
                continue
            yield str(provider_key), candidate, info


def _context_from_info(info: dict) -> int | None:
    limit = info.get("limit")
    if not isinstance(limit, dict):
        return None
    for key in ("context", "context_window", "context_length"):
        value = _to_int(limit.get(key))
        if value is not None and value > 0:
            return value
    return None


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _cost_from_info(info: dict) -> dict[str, float] | None:
    cost = info.get("cost")
    if not isinstance(cost, dict):
        return None
    result: dict[str, float] = {}
    found = False
    for key in _COST_KEYS:
        value = _to_float(cost.get(key))
        if value is None:
            result[key] = 0.0
        else:
            result[key] = value
            found = True
    return result if found else None


def _lookup_context_info(
    catalog: dict,
    model: str,
    preferred: set[str],
) -> int | None:
    tiers: list[tuple[set[str] | None, bool]] = []
    if preferred:
        tiers.extend(((preferred, False), (preferred, True)))
    tiers.extend(((None, False), (None, True)))

    for providers, normalized in tiers:
        best: int | None = None
        for _, _, info in _iter_model_infos(catalog, model, providers, normalized):
            value = _context_from_info(info)
            if value is not None and (best is None or value > best):
                best = value
        if best is not None:
            return best
    return None


def _lookup_cost_info(
    catalog: dict,
    model: str,
    preferred: set[str],
) -> dict[str, float] | None:
    tiers: list[tuple[set[str] | None, bool]] = []
    if preferred:
        tiers.extend(((preferred, False), (preferred, True)))
    tiers.extend(((None, False), (None, True)))

    for providers, normalized in tiers:
        best: dict[str, float] | None = None
        best_context = -1
        for _, _, info in _iter_model_infos(catalog, model, providers, normalized):
            cost = _cost_from_info(info)
            if cost is None:
                continue
            context = _context_from_info(info) or 0
            if best is None or context > best_context:
                best = cost
                best_context = context
        if best is not None:
            return best
    return None


# ── context limits ──────────────────────────────────────────────────────────
def _static_context(model: str) -> int:
    name = _normalize_model(model)
    if "gpt-4.1" in name:
        return 1_047_576
    if "gpt-4o" in name:
        return 128_000
    if "gpt-4-turbo" in name:
        return 128_000
    if name.startswith("gpt-5") or "gpt-5" in name:
        return 400_000
    if re.match(r"^o[34](?:[-_.]|$)", name):
        return 200_000
    if name.startswith("claude") or "claude-" in name:
        return 200_000
    if "gemini-1.5" in name or re.match(r"^gemini-2(?:[.\-/]|$)", name):
        return 1_048_576
    if name.startswith("deepseek") or "deepseek-" in name:
        return 131_072
    if name.startswith("grok") or "grok-" in name:
        return 131_072
    if "qwen" in name:
        return 131_072
    if "llama" in name:
        return 131_072
    if "mistral" in name:
        return 131_072
    return 128_000


def context_limit(
    model: str,
    base_url: str | None = None,
    provider_id: str | None = None,
    prefs: dict | None = None,
) -> tuple[int, str]:
    """Resolve the context window for ``model`` and where the value came from.

    Sources are ``env``, ``prefs``, ``models.dev``, and ``static``.
    """
    env_value = _to_int(os.environ.get("MARKIZ_CONTEXT_WINDOW"))
    if env_value is not None and env_value > 0:
        return env_value, "env"

    if isinstance(prefs, dict):
        pref_value = _to_int(prefs.get("context_window"))
        if pref_value is not None and pref_value > 0:
            return pref_value, "prefs"

    catalog = load_catalog()
    if catalog:
        preferred = _preferred_providers(catalog, base_url, provider_id)
        value = _lookup_context_info(catalog, model, preferred)
        if value is not None:
            return value, "models.dev"

    return _static_context(model), "static"


def _model_cost(
    model: str,
    base_url: str | None = None,
    provider_id: str | None = None,
) -> dict[str, float] | None:
    catalog = load_catalog()
    if not catalog:
        return None
    preferred = _preferred_providers(catalog, base_url, provider_id)
    return _lookup_cost_info(catalog, model, preferred)


def model_cost(model: str, base_url: str | None = None) -> dict[str, float] | None:
    """Return USD prices per 1M tokens, or ``None`` when the model is unknown."""
    return _model_cost(model, base_url)


# ── token estimation / formatting ───────────────────────────────────────────
def _text_tokens(text: str) -> int:
    if not text:
        return 0
    return int(math.ceil(len(text) / _CHARS_PER_TOKEN))


def _json_tokens(value: Any) -> int:
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        text = str(value)
    return _text_tokens(text)


_IMAGE_BLOCKS = {"image", "input_image", "image_url", "output_image"}


def _estimate_block(block: Any) -> int:
    if isinstance(block, str):
        return _text_tokens(block)
    if not isinstance(block, dict):
        return _text_tokens(str(block))

    block_type = str(block.get("type") or "").lower()
    if block_type in _IMAGE_BLOCKS:
        return 1000
    if block_type in {"text", "input_text", "output_text"}:
        text = block.get("text")
        return _text_tokens(text) if isinstance(text, str) else _json_tokens(block)
    if block_type == "tool_use":
        name = block.get("name")
        return 4 + _text_tokens(str(name or "")) + _json_tokens(block.get("input"))
    if block_type == "tool_result":
        return (
            4
            + _estimate_content(block.get("content"))
            + _text_tokens(str(block.get("tool_use_id") or ""))
        )
    if block_type in {"tool_call", "function_call", "function"}:
        return 4 + _json_tokens(block)
    return _json_tokens(block)


def _estimate_content(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return _text_tokens(content)
    if isinstance(content, list):
        return sum(_estimate_block(block) for block in content)
    if isinstance(content, dict):
        return _estimate_block(content)
    return _text_tokens(str(content))


def _estimate_tool_call(call: Any) -> int:
    if not isinstance(call, dict):
        return _text_tokens(str(call))
    function = call.get("function")
    if isinstance(function, dict):
        name = function.get("name")
        arguments = function.get("arguments")
        tokens = 4 + _text_tokens(str(name or ""))
        if isinstance(arguments, str):
            tokens += _text_tokens(arguments)
        else:
            tokens += _json_tokens(arguments)
        return tokens
    return 4 + _json_tokens(call)


def estimate_tokens(messages: list[dict]) -> int:
    """Return a deterministic approximate prompt-token count for ``messages``."""
    if not isinstance(messages, list):
        return 0

    total = 0
    for message in messages:
        if not isinstance(message, dict):
            total += 4 + _text_tokens(str(message))
            continue

        total += 4  # per-message framing overhead
        role = message.get("role")
        if isinstance(role, str):
            total += _text_tokens(role)

        total += _estimate_content(message.get("content"))

        for key in ("reasoning_content", "reasoning"):
            value = message.get(key)
            if isinstance(value, str):
                total += _text_tokens(value)

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            total += sum(_estimate_tool_call(call) for call in tool_calls)

        name = message.get("name")
        if isinstance(name, str):
            total += _text_tokens(name)
        tool_call_id = message.get("tool_call_id")
        if isinstance(tool_call_id, str):
            total += _text_tokens(tool_call_id)

    return max(0, int(total))


def format_tokens(n: int) -> str:
    """Format a token count compactly: ``999``, ``12.3k``, ``1.05M``."""
    try:
        value = abs(float(n))
    except (TypeError, ValueError):
        return "0"
    sign = "-" if n < 0 else ""

    if value < 1_000:
        return f"{sign}{int(round(value))}"
    if value < 1_000_000:
        scaled = value / 1_000
        if scaled < 100:
            text = f"{scaled:.1f}"
        else:
            text = f"{scaled:.0f}"
        suffix = "k"
    else:
        scaled = value / 1_000_000
        if scaled < 10:
            text = f"{scaled:.2f}"
        elif scaled < 100:
            text = f"{scaled:.1f}"
        else:
            text = f"{scaled:.0f}"
        suffix = "M"

    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{sign}{text}{suffix}"


# ── combined status / cost math ─────────────────────────────────────────────
def cost_estimate(
    cost: dict | None,
    prompt_tokens: int,
    completion_tokens: int,
    cache_read: int = 0,
) -> float | None:
    """Estimate request cost in USD from per-1M-token prices."""
    if not isinstance(cost, dict):
        return None

    input_price = _to_float(cost.get("input")) or 0.0
    output_price = _to_float(cost.get("output")) or 0.0
    cache_price = _to_float(cost.get("cache_read"))

    prompt = max(0, int(prompt_tokens))
    completion = max(0, int(completion_tokens))
    cached = max(0, min(int(cache_read), prompt))
    uncached = prompt - cached

    if cache_price is None:
        cache_price = input_price

    return (
        uncached * input_price / 1_000_000
        + cached * cache_price / 1_000_000
        + completion * output_price / 1_000_000
    )


def context_status(
    model: str,
    base_url: str | None,
    provider_id: str | None,
    messages: list[dict],
    prefs: dict | None = None,
) -> dict:
    """Return a compact snapshot for context-window UI indicators."""
    limit, source = context_limit(model, base_url, provider_id, prefs)
    estimated = estimate_tokens(messages)
    percent = round(estimated / limit * 100, 2) if limit > 0 else 0.0
    return {
        "limit": limit,
        "source": source,
        "estimated": estimated,
        "percent": percent,
        "remaining": max(0, limit - estimated),
        "cost": _model_cost(model, base_url, provider_id),
    }

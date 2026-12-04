"""Configuration loading for MarkizAgent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "MarkizAgent"
VERSION = "1.9.0"
PREFS_PATH = Path.home() / ".markizagent" / "config.json"

INSTRUCTION_FILES = ("AGENTS.md", "MARKIZ.md")
GLOBAL_INSTRUCTION_FILES = (
    Path.home() / ".markizagent" / "AGENTS.md",
    Path.home() / ".markizagent" / "MARKIZ.md",
    Path.home() / ".config" / "opencode" / "AGENTS.md",
)
INSTRUCTION_CHAR_LIMIT = 60_000
INSTRUCTION_TOTAL_LIMIT = 120_000


def load_instructions(workspace: Path) -> list[tuple[str, str]]:
    """Load project and global instruction files (AGENTS.md / MARKIZ.md)."""
    paths: list[Path] = []
    for name in INSTRUCTION_FILES:
        paths.append(workspace / name)
        paths.append(workspace / ".markizagent" / name)
    paths.extend(GLOBAL_INSTRUCTION_FILES)

    seen: set[Path] = set()
    found: list[tuple[str, str]] = []
    total = 0
    for path in paths:
        try:
            resolved = path.expanduser().resolve()
            if resolved in seen or not resolved.is_file():
                continue
            seen.add(resolved)
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        text = text.strip()
        if not text:
            continue
        if len(text) > INSTRUCTION_CHAR_LIMIT:
            text = text[:INSTRUCTION_CHAR_LIMIT] + "\n… [instruction file truncated]"
        if total + len(text) > INSTRUCTION_TOTAL_LIMIT:
            remaining = max(0, INSTRUCTION_TOTAL_LIMIT - total)
            text = text[:remaining] + "\n… [instruction budget exhausted]"
        found.append((str(resolved), text))
        total += len(text)
        if total >= INSTRUCTION_TOTAL_LIMIT:
            break
    return found


def load_prefs() -> dict:
    try:
        import json

        data = json.loads(PREFS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_prefs(data: dict) -> None:
    import json

    try:
        PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
        PREFS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def load_dotenv(path: Path) -> None:
    """Minimal .env loader (no extra dependency). Does not override real env vars."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return

    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


@dataclass
class Config:
    workspace: Path
    model: str
    api_key: str = ""
    base_url: str | None = None
    yolo: bool = False
    max_steps: int = 24
    temperature: float = 0.2
    provider_id: str | None = None
    context_window: int | None = None
    compact_at: float = 0.85
    credential_source: str = "none"

    @property
    def has_credentials(self) -> bool:
        if self.api_key or self.base_url:
            return True
        # OpenCode already knows about the user's providers and keys. Don't nag
        # for MARKIZ_API_KEY when a working setup is one picker away.
        try:
            from .accounts import load_accounts

            if load_accounts():
                return True
        except Exception:
            pass
        try:
            from .providers import load_opencode_choices

            if any(choice.base_url for choice in load_opencode_choices()):
                return True
        except Exception:
            pass
        return False

    def instructions(self) -> list[tuple[str, str]]:
        return load_instructions(self.workspace)

    def system_prompt(self) -> str:
        base = f"""You are MarkizAgent, a terminal coding agent working inside this workspace:
{self.workspace}

You can inspect and modify files with these tools:
  list_dir, read_file, write_file, append_file, edit_file,
  delete_file, move_file, make_dir, search, run_command,
  and any MCP tools exposed by the configured servers.

Rules:
- Always look before you touch: read a file (or list the directory) before changing it.
- Use edit_file for small targeted changes, write_file for new files or full rewrites.
- Use relative paths inside the workspace. Never try to access anything outside it.
- delete_file and run_command need user approval. Briefly say what you are about to do.
- Verify your work when reasonable (re-read the file, run a quick command or tests).
- Be concise. Do not dump whole files back to the user — describe the change.
- Answer in the language the user writes in.
- If the request is genuinely ambiguous, ask one short clarifying question instead of guessing.
- When the conversation is compacted, a detailed checkpoint summary is your memory:
  trust it, but re-read files before making further edits.
"""

        extra = self.instructions()
        if not extra:
            return base
        chunks = [base, "\n# Project and user instructions\n"]
        for path, text in extra:
            chunks.append(f"\n## {path}\n\n{text}\n")
        chunks.append(
            "\nThese instruction files are authoritative. Follow them unless they "
            "conflict with the tool safety rules above.\n"
        )
        return "".join(chunks)


def build_config(
    workspace: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    yolo: bool = False,
) -> Config:
    load_dotenv(Path.cwd() / ".env")
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    prefs = load_prefs()

    env_model = (os.environ.get("MARKIZ_MODEL") or "").strip()
    env_base = (os.environ.get("MARKIZ_BASE_URL") or "").strip()
    env_key = (
        os.environ.get("MARKIZ_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    ).strip()

    # A model picked in the UI wins over .env (but not over CLI flags),
    # otherwise the picker would not survive a restart.
    picked = prefs if prefs.get("model_source") == "picker" else {}
    saved_model = (picked.get("model") or "").strip() or None
    saved_base = picked.get("base_url")
    provider_id = picked.get("opencode_provider")

    resolved_model = model or saved_model or env_model or prefs.get("model") or "gpt-4o-mini"
    if base_url is not None:
        resolved_base = base_url.strip() or None
    elif saved_base is not None:
        resolved_base = (saved_base or "").strip() or None
    else:
        resolved_base = env_base or None

    # A model picked from OpenCode keeps its key in OpenCode's auth/config;
    # resolve it again instead of copying secrets into our own config.
    resolved_key = ""
    credential_source = "none"
    if provider_id:
        try:
            from .providers import provider_credentials

            creds = provider_credentials(str(provider_id)) or {}
        except Exception:
            creds = {}
        creds_base = (creds.get("base_url") or "").strip() or None
        if creds_base and (not resolved_base or creds_base.rstrip("/") == resolved_base.rstrip("/")):
            resolved_base = resolved_base or creds_base
            resolved_key = (creds.get("api_key") or "").strip()
            if resolved_key:
                credential_source = "opencode"

    # Keys added from the F3 provider manager.
    if not resolved_key and resolved_base:
        try:
            from .accounts import account_for_base

            account = account_for_base(resolved_base)
        except Exception:
            account = None
        if account:
            resolved_key = str(account.get("api_key") or "").strip()
            if resolved_key:
                credential_source = "saved"
            if not resolved_key and account.get("id"):
                try:
                    from .providers import provider_credentials

                    creds = provider_credentials(str(account["id"])) or {}
                    resolved_key = (creds.get("api_key") or "").strip()
                    if resolved_key:
                        credential_source = "opencode"
                except Exception:
                    pass

    if not resolved_key and env_key:
        resolved_key = env_key
        credential_source = "env"

    # Sync with the credentials OpenCode already has. This keeps MarkizAgent
    # drop-in friendly: no MARKIZ_API_KEY is required when OpenCode is configured.
    try:
        from .providers import load_opencode_choices

        choices = load_opencode_choices()
    except Exception:
        choices = []

    if choices:
        def norm_base(value: str | None) -> str:
            return (value or "").strip().rstrip("/").lower()

        base_key = norm_base(resolved_base)
        model_key = (resolved_model or "").strip().lower()
        provider_hint = (
            provider_id
            or (os.environ.get("MARKIZ_OPENCODE_PROVIDER") or "").strip()
            or (os.environ.get("MARKIZ_PROVIDER") or "").strip()
        )

        def matches(choice) -> int:
            score = 0
            if provider_hint and choice.provider_id == provider_hint:
                score += 100
            if base_key and norm_base(choice.base_url) == base_key:
                score += 30
            if model_key and choice.model.lower() == model_key:
                score += 20
            if choice.provider and choice.provider.lower() == str(prefs.get("provider") or "").lower():
                score += 10
            return score

        best = max(choices, key=matches)
        score = matches(best)
        if score > 0:
            provider_id = provider_id or best.provider_id
            if not resolved_key:
                resolved_key = str(best.api_key or "").strip()
                if resolved_key:
                    credential_source = "opencode"
            if not resolved_base:
                resolved_base = best.base_url
            if not model and not saved_model and not env_model:
                resolved_model = best.model or resolved_model
        elif not (model or saved_model or resolved_base or env_key):
            # First launch with no explicit settings: prefer a free OpenCode
            # model, then fall back to any configured OpenCode provider.
            try:
                from .providers import DEFAULT_FREE_MODEL
            except Exception:
                DEFAULT_FREE_MODEL = "deepseek-v4.1-flash-free"
            free_candidate = next(
                (
                    choice
                    for choice in choices
                    if choice.source == "free" and choice.model == DEFAULT_FREE_MODEL
                ),
                None,
            ) or next(
                (choice for choice in choices if choice.source == "free" and choice.model),
                None,
            )
            if free_candidate is not None:
                provider_id = free_candidate.provider_id
                resolved_model = free_candidate.model
                resolved_base = free_candidate.base_url
                resolved_key = str(free_candidate.api_key or "").strip()
                credential_source = "opencode-free"
            else:
                def preferred(choice) -> tuple[int, str, str]:
                    name = f"{choice.provider} {choice.provider_id or ''}".lower()
                    priority = 0
                    if "markiz" in name or "reforrm" in name:
                        priority += 5
                    if choice.api_key:
                        priority += 2
                    if choice.base_url:
                        priority += 1
                    return (priority, choice.provider.lower(), choice.label.lower())

                candidate = max(
                    (choice for choice in choices if choice.model),
                    key=preferred,
                    default=None,
                )
                if candidate is not None:
                    provider_id = candidate.provider_id
                    resolved_model = candidate.model
                    resolved_base = candidate.base_url
                    resolved_key = str(candidate.api_key or "").strip()
                    credential_source = "opencode" if resolved_key else "local"

    if not resolved_key and resolved_base and any(
        host in resolved_base.lower()
        for host in ("localhost", "127.0.0.1", "0.0.0.0")
    ):
        credential_source = "local"
    elif not resolved_key and resolved_base and credential_source == "none":
        credential_source = "base-url"

    context_window: int | None = None
    raw_context = (os.environ.get("MARKIZ_CONTEXT_WINDOW") or "").strip()
    if not raw_context:
        raw_context = str(picked.get("context_window") or "").strip()
    if raw_context.isdigit() and int(raw_context) > 0:
        context_window = int(raw_context)

    try:
        compact_at = float(
            os.environ.get("MARKIZ_COMPACT_AT")
            or picked.get("compact_at")
            or 0.85
        )
    except (TypeError, ValueError):
        compact_at = 0.85
    compact_at = min(0.99, max(0.5, compact_at))

    return Config(
        workspace=Path(
            workspace
            or os.environ.get("MARKIZ_WORKSPACE")
            or Path.cwd()
        ).expanduser().resolve(),
        model=str(resolved_model).strip(),
        api_key=resolved_key,
        base_url=resolved_base,
        yolo=yolo or _as_bool(os.environ.get("MARKIZ_YOLO")),
        max_steps=int(os.environ.get("MARKIZ_MAX_STEPS") or 24),
        temperature=float(os.environ.get("MARKIZ_TEMPERATURE") or 0.2),
        provider_id=str(provider_id).strip() if provider_id else None,
        context_window=context_window,
        compact_at=compact_at,
        credential_source=credential_source,
    )

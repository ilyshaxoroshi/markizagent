"""Configuration loading for MarkizAgent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "MarkizAgent"
VERSION = "1.7.0"
PREFS_PATH = Path.home() / ".markizagent" / "config.json"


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

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key) or bool(self.base_url)

    def system_prompt(self) -> str:
        return f"""You are MarkizAgent, a terminal coding agent working inside this workspace:
{self.workspace}

You can inspect and modify files with these tools:
  list_dir, read_file, write_file, append_file, edit_file,
  delete_file, move_file, make_dir, search, run_command

Rules:
- Always look before you touch: read a file (or list the directory) before changing it.
- Use edit_file for small targeted changes, write_file for new files or full rewrites.
- Use relative paths inside the workspace. Never try to access anything outside it.
- delete_file and run_command need user approval. Briefly say what you are about to do.
- Verify your work when reasonable (re-read the file, run a quick command or tests).
- Be concise. Do not dump whole files back to the user — describe the change.
- Answer in the language the user writes in.
- If the request is genuinely ambiguous, ask one short clarifying question instead of guessing.
"""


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

    # Keys added from the F3 provider manager.
    if not resolved_key and resolved_base:
        try:
            from .accounts import account_for_base

            account = account_for_base(resolved_base)
        except Exception:
            account = None
        if account:
            resolved_key = str(account.get("api_key") or "").strip()
            if not resolved_key and account.get("id"):
                try:
                    from .providers import provider_credentials

                    creds = provider_credentials(str(account["id"])) or {}
                    resolved_key = (creds.get("api_key") or "").strip()
                except Exception:
                    pass

    resolved_key = resolved_key or env_key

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
    )

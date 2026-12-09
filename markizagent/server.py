"""Web GUI server: the same agent engine served over HTTP + SSE.

Used by the browser UI in ``markizagent/web`` and by the Android (Capacitor)
app, which is a WebView shell around that UI. Run with
``markizagent --serve --port 8765``. Standard library only, so it also works
in the minimal Termux install where the TUI dependencies are absent.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import os
import queue
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .accounts import (
    PRESET_BY_BASE,
    PRESET_BY_ID,
    account_choices,
    account_for_base,
    builtin_choices,
    save_account,
)
from .agent import Agent
from .attachments import Attachment
from .config import VERSION, Config, load_prefs, save_prefs
from .mcp import MCPManager
from .providers import (
    Choice,
    fetch_endpoint_models,
    load_opencode_choices,
    provider_credentials,
)
from .tools import Tools

WEB_DIR = Path(__file__).parent / "web"
MAX_BODY = 32 * 1024 * 1024
CONFIRM_TIMEOUT = 300.0
GROUP_NAMES = {
    "free": "Free models",
    "opencode": "OpenCode",
    "account": "Saved providers",
    "builtin": "Providers",
    "live": "Endpoint",
    "manual": "Manual",
}


def _now() -> str:
    return time.strftime("%H:%M")


def _custom_provider_id(name: str, base_url: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "provider"
    digest = hashlib.sha1(base_url.strip().lower().encode("utf-8")).hexdigest()[:6]
    return f"custom-{slug}-{digest}"


def _preset_for_base(base_url: str) -> Any | None:
    wanted = base_url.strip().rstrip("/").lower()
    for preset in PRESET_BY_BASE.values():
        if preset.base_url.rstrip("/").lower() == wanted:
            return preset
    return None


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


class SessionUI:
    """AgentUI adapter: appends to the session log and broadcasts events."""

    def __init__(self, session: "Session") -> None:
        self.session = session
        self._assistant_id: str | None = None
        self._tools_open: list[str] = []

    async def assistant_start(self) -> None:
        session = self.session
        entry = session.add_entry(
            {"kind": "assistant", "text": "", "model": session.config.model, "streaming": True}
        )
        self._assistant_id = entry["id"]

    async def assistant_delta(self, text: str) -> None:
        session = self.session
        if self._assistant_id is None:
            await self.assistant_start()
        entry = session.find_entry(self._assistant_id or "")
        if entry is None:
            return
        entry["text"] += text
        session.emit_entry(entry)

    async def assistant_meta(self, meta: dict[str, Any]) -> None:
        session = self.session
        entry = session.find_entry(self._assistant_id or "")
        keep = {
            k: meta.get(k)
            for k in ("model", "duration", "ttft", "tokens", "prompt_tokens", "completion_tokens", "cost")
            if meta.get(k) is not None
        }
        context = meta.get("context") or {}
        keep["context"] = {
            k: context.get(k)
            for k in ("used", "limit", "percent", "total_cost", "model")
            if context.get(k) is not None
        }
        if entry is not None:
            entry["meta"] = keep
            if keep.get("model"):
                entry["model"] = keep["model"]
            session.emit_entry(entry)
        self._assistant_id = None

    async def assistant_end(self) -> None:
        session = self.session
        entry = session.find_entry(self._assistant_id or "")
        if entry is not None:
            entry["streaming"] = False
            session.emit_entry(entry)
        self._assistant_id = None

    async def tool_start(self, name: str, args: dict[str, Any]) -> None:
        session = self.session
        summary = ""
        try:
            summary = json.dumps(args, ensure_ascii=False)[:300]
        except (TypeError, ValueError):
            summary = str(args)[:300]
        entry = session.add_entry(
            {
                "kind": "tool",
                "text": "",
                "tool": {"name": name, "args": summary, "ok": None, "result": ""},
            }
        )
        self._tools_open.append(entry["id"])

    async def tool_end(self, name: str, ok: bool, text: str) -> None:
        session = self.session
        entry_id = self._tools_open.pop(0) if self._tools_open else None
        entry = session.find_entry(entry_id or "")
        if entry is None:
            entry = session.add_entry(
                {"kind": "tool", "text": "", "tool": {"name": name, "args": "", "ok": ok, "result": _clip(text, 4000)}}
            )
            return
        entry["tool"] = {
            "name": entry["tool"].get("name") or name,
            "args": entry["tool"].get("args") or "",
            "ok": bool(ok),
            "result": _clip(text, 4000),
        }
        session.emit_entry(entry)

    async def agent_notice(self, text: str, style: str = "") -> None:
        self.session.add_entry({"kind": "notice", "text": str(text), "style": style})

    async def context_changed(self, status: dict[str, Any]) -> None:
        keep = {
            k: status.get(k)
            for k in ("model", "limit", "used", "percent", "last_usage", "total_cost")
            if status.get(k) is not None
        }
        self.session.last_context = keep
        self.session.emit({"type": "context", "context": keep})


class Session:
    def __init__(self, base_config: Config) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.config = dataclasses.replace(base_config)
        self.lock = threading.Lock()
        self.log: list[dict[str, Any]] = []
        self.subscribers: set[queue.Queue] = set()
        self.busy = False
        self.last_context: dict[str, Any] = {}
        self._future: Any = None
        self._pending_confirm: dict[str, Any] | None = None
        self._mcp_started = False

        self.ui = SessionUI(self)
        self.tools = Tools(
            self.config.workspace, confirm=self._confirm, yolo=self.config.yolo
        )
        self.mcp = MCPManager(self.config.workspace, VERSION)
        self.tools.set_mcp(self.mcp)
        self.agent = Agent(self.config, self.tools, self.ui)

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name=f"session-{self.id}", daemon=True
        )
        self._thread.start()
        try:
            self.last_context = self.agent.context_info()
            self.last_context = {
                k: self.last_context.get(k)
                for k in ("model", "limit", "used", "percent", "last_usage", "total_cost")
            }
        except Exception:
            self.last_context = {}

    # -- log / events ---------------------------------------------------------
    def add_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        entry = {"id": uuid.uuid4().hex[:10], "time": _now(), **entry}
        with self.lock:
            self.log.append(entry)
        self.emit({"type": "entry", "entry": dict(entry)})
        return entry

    def find_entry(self, entry_id: str) -> dict[str, Any] | None:
        with self.lock:
            for entry in self.log:
                if entry.get("id") == entry_id:
                    return entry
        return None

    def emit_entry(self, entry: dict[str, Any]) -> None:
        self.emit({"type": "entry", "entry": dict(entry)})

    def emit(self, event: dict[str, Any]) -> None:
        event = {"session_id": self.id, **event}
        with self.lock:
            targets = list(self.subscribers)
        for target in targets:
            try:
                target.put_nowait(event)
            except queue.Full:
                pass

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self.lock:
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            self.subscribers.discard(q)

    def title(self) -> str:
        with self.lock:
            for entry in self.log:
                if entry.get("kind") == "user" and str(entry.get("text") or "").strip():
                    return _clip(str(entry["text"]).strip(), 42)
        return "New chat"

    def info(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title(),
            "model": self.config.model,
            "busy": self.busy,
            "yolo": bool(self.tools.yolo),
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            entries = [dict(e) for e in self.log]
        return {
            "session": self.info(),
            "entries": entries,
            "context": self.last_context,
        }

    # -- confirmation ---------------------------------------------------------
    async def _confirm(self, title: str, detail: str) -> bool:
        pending: dict[str, Any] = {
            "id": uuid.uuid4().hex[:10],
            "event": threading.Event(),
            "result": False,
        }
        with self.lock:
            self._pending_confirm = pending
        self.emit(
            {
                "type": "confirm_request",
                "id": pending["id"],
                "title": title,
                "detail": _clip(detail, 4000),
            }
        )
        try:
            allowed = await asyncio.to_thread(pending["event"].wait, CONFIRM_TIMEOUT)
            return bool(allowed and pending["result"])
        finally:
            with self.lock:
                if self._pending_confirm is pending:
                    self._pending_confirm = None
            self.emit({"type": "confirm_resolved", "id": pending["id"]})

    def resolve_confirm(self, confirm_id: str, allow: bool) -> bool:
        with self.lock:
            pending = self._pending_confirm
        if pending is None or pending.get("id") != confirm_id:
            return False
        pending["result"] = bool(allow)
        pending["event"].set()
        return True

    # -- turns ------------------------------------------------------------------
    def submit_turn(
        self,
        text: str,
        attachments: list[Attachment],
        temp_paths: list[Path],
        attachment_labels: list[dict[str, Any]],
    ) -> bool:
        with self.lock:
            if self.busy:
                return False
            self.busy = True
        self.add_entry(
            {"kind": "user", "text": text, "attachments": attachment_labels}
        )
        self.emit({"type": "busy", "busy": True})
        self._future = asyncio.run_coroutine_threadsafe(
            self._run_turn(text, attachments, temp_paths), self._loop
        )
        return True

    async def _run_turn(
        self,
        text: str,
        attachments: list[Attachment],
        temp_paths: list[Path],
    ) -> None:
        try:
            if not self._mcp_started:
                self._mcp_started = True
                try:
                    await self.mcp.start()
                    count = len(self.mcp.schemas())
                    if count:
                        await self.ui.agent_notice(
                            f"MCP ready · {count} tool{'s' if count != 1 else ''}", "muted"
                        )
                except Exception:
                    pass  # builtin tools still work without MCP
            await self.agent.send(text, attachments)
        except asyncio.CancelledError:
            await self.ui.agent_notice("stopped", "accent")
        except Exception as exc:  # noqa: BLE001 - surface to the GUI, keep server alive
            await self.ui.agent_notice(f"error: {type(exc).__name__}: {exc}", "error")
        finally:
            for path in temp_paths:
                try:
                    path.unlink()
                except OSError:
                    pass
            with self.lock:
                self.busy = False
                self._future = None
            self.emit({"type": "busy", "busy": False})

    def stop(self) -> bool:
        future = self._future
        if future is None:
            return False
        try:
            return bool(future.cancel())
        except Exception:
            return False

    # -- model ------------------------------------------------------------------
    def apply_choice(self, choice: Choice) -> tuple[bool, str]:
        previous_base = self.config.base_url
        base = choice.base_url if choice.base_url is not None else previous_base

        key = str(choice.api_key or "").strip()
        if (
            not key
            and base
            and previous_base
            and base.rstrip("/").lower() == previous_base.rstrip("/").lower()
        ):
            key = self.config.api_key
        if not key and base:
            account = account_for_base(base)
            if account:
                key = str(account.get("api_key") or "").strip()
        if not key and base:
            env_base = (os.environ.get("MARKIZ_BASE_URL") or "").rstrip("/").lower()
            env_key = (
                os.environ.get("MARKIZ_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
            ).strip()
            if env_key and env_base and base.rstrip("/").lower() == env_base:
                key = env_key
        if not key and choice.provider_id:
            credentials = provider_credentials(choice.provider_id) or {}
            key = str(credentials.get("api_key") or "").strip()

        self.agent.reconfigure(choice.model, base, key)
        if choice.source == "free":
            self.config.credential_source = "opencode-free"
            self.config.provider_id = choice.provider_id
        self._persist_picker(choice.model, base, choice.provider, choice.provider_id if choice.source in {"opencode", "free"} else None)
        return True, f"model {choice.label} · {choice.provider}"

    def _persist_picker(
        self, model: str, base: str | None, provider: str, opencode_provider: str | None
    ) -> None:
        prefs = load_prefs()
        prefs.update(
            {
                "model": model,
                "base_url": base,
                "provider": provider,
                "model_source": "picker",
            }
        )
        if opencode_provider:
            prefs["opencode_provider"] = opencode_provider
        else:
            prefs.pop("opencode_provider", None)
        save_prefs(prefs)

    def apply_key(
        self, api_key: str, base_url: str, model: str, name: str = ""
    ) -> tuple[bool, str]:
        """Save an API key like the desktop F3 manager, then use it now."""
        base = (base_url or "").strip().rstrip("/")
        if not base:
            base = "https://api.openai.com/v1"
        if not base.lower().startswith(("http://", "https://")):
            return False, "Base URL must start with http:// or https://"
        preset = _preset_for_base(base)
        key = (api_key or "").strip()
        if not key and not (preset is not None and not preset.needs_key):
            return False, "API key is required"
        provider_id = preset.id if preset else _custom_provider_id(name or "provider", base)
        provider_name = (name or "").strip() or (preset.name if preset else "Custom provider")
        existing = account_for_base(base) or {}
        model_final = (
            (model or "").strip()
            or str(existing.get("model") or "").strip()
            or (preset.models[0] if preset is not None and preset.models else "")
            or self.config.model
        )
        save_account(provider_id, provider_name, base, key, model_final)
        self.agent.reconfigure(model_final, base, key)
        self.config.credential_source = "saved"
        self.config.provider_id = provider_id
        self._persist_picker(model_final, base, provider_name, None)
        message = f"provider saved · {provider_name}"
        self.add_entry({"kind": "notice", "text": message, "style": "muted"})
        self.emit(
            {"type": "model_changed", "model": model_final, "provider": provider_name}
        )
        try:
            self.last_context = self.agent.context_info()
            self.last_context = {
                k: self.last_context.get(k)
                for k in ("model", "limit", "used", "percent", "last_usage", "total_cost")
            }
        except Exception:
            pass
        return True, message

    def key_info(self) -> dict[str, Any]:
        """Key status for the settings UI — never returns the secret itself."""
        key = (self.config.api_key or "").strip()
        base = self.config.base_url or ""
        host = urlparse(base).netloc if base else ""
        return {
            "configured": bool(key),
            "source": self.config.credential_source or "none",
            "base_url": base,
            "host": host,
            "model": self.config.model,
            "key_hint": f"…{key[-4:]}" if len(key) >= 4 else "",
        }


class ServerState:
    def __init__(self, base_config: Config) -> None:
        self.base_config = base_config
        self.lock = threading.Lock()
        self.sessions: dict[str, Session] = {}
        self.create_session()

    def create_session(self) -> Session:
        session = Session(self.base_config)
        with self.lock:
            self.sessions[session.id] = session
        return session

    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        with self.lock:
            return self.sessions.get(session_id)

    def list_sessions(self) -> list[Session]:
        with self.lock:
            return list(self.sessions.values())


def _safe_name(name: str) -> str:
    base = Path(name or "file").name
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "file"
    return base[:120]


def _materialize_attachments(
    session: Session, raw_items: Any
) -> tuple[list[Attachment], list[Path], list[dict[str, Any]]]:
    attachments: list[Attachment] = []
    temp_paths: list[Path] = []
    labels: list[dict[str, Any]] = []
    if not isinstance(raw_items, list):
        return attachments, temp_paths, labels
    upload_dir = session.config.workspace / ".markizagent" / "uploads"
    for item in raw_items[:10]:
        if not isinstance(item, dict):
            continue
        name = _safe_name(str(item.get("name") or "file"))
        data: bytes | None = None
        text_value = item.get("text")
        data_url = str(item.get("data_url") or "")
        if isinstance(text_value, str) and text_value:
            data = text_value.encode("utf-8", errors="replace")
        elif data_url:
            encoded = data_url.split(",", 1)[-1] if "," in data_url else data_url
            try:
                data = base64.b64decode(encoded, validate=False)
            except Exception:
                continue
        if not data:
            continue
        if len(data) > 20 * 1024 * 1024:
            continue
        try:
            upload_dir.mkdir(parents=True, exist_ok=True)
            path = upload_dir / f"{uuid.uuid4().hex[:8]}-{name}"
            path.write_bytes(data)
        except OSError:
            continue
        temp_paths.append(path)
        try:
            attachment = Attachment.from_path(path)
        except OSError:
            continue
        attachments.append(attachment)
        labels.append(
            {"name": name, "kind": attachment.kind, "size": attachment.size}
        )
    return attachments, temp_paths, labels


def _collect_choices(session: Session | None) -> list[Choice]:
    choices: list[Choice] = []
    for loader in (load_opencode_choices, account_choices, builtin_choices):
        try:
            choices.extend(loader())
        except Exception:
            continue
    seen: set[tuple[str, str, str]] = set()
    unique: list[Choice] = []
    for choice in choices:
        key = (choice.model.lower(), (choice.base_url or "").lower(), choice.provider.lower())
        if key in seen:
            continue
        seen.add(key)
        unique.append(choice)
    if session is not None and session.config.base_url:
        try:
            live = asyncio.run(
                fetch_endpoint_models(
                    session.config.base_url,
                    session.config.api_key,
                    provider_name="endpoint",
                    timeout=8.0,
                )
            )
            unique.extend(live)
        except Exception:
            pass
    return unique


def _serialize_choice(choice: Choice) -> dict[str, Any]:
    return {
        "model": choice.model,
        "label": choice.label,
        "provider": choice.provider,
        "provider_id": choice.provider_id or "",
        "source": choice.source,
        "group": GROUP_NAMES.get(choice.source, choice.source or "Manual"),
    }


def _resolve_choice(
    session: Session, model: str, provider: str, source: str
) -> Choice:
    candidates: list[Choice] = []
    for loader in (load_opencode_choices, account_choices, builtin_choices):
        try:
            candidates.extend(loader())
        except Exception:
            continue
    for choice in candidates:
        if choice.model != model:
            continue
        if source and choice.source != source:
            continue
        if provider and provider not in {choice.provider_id or "", choice.provider}:
            continue
        return choice
    return Choice(
        model=model,
        label=model,
        provider=provider or "manual",
        base_url=session.config.base_url,
        api_key=session.config.api_key,
        source="manual",
    )


class _Handler(BaseHTTPRequestHandler):
    server_version = f"MarkizAgent/{VERSION}"
    state: ServerState

    # -- helpers ----------------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("request too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        return data if isinstance(data, dict) else {}

    def _session(self, params: dict[str, Any], payload: dict[str, Any]) -> Session | None:
        session_id = (
            payload.get("session_id")
            or (params.get("session_id") or [None])[0]
        )
        session = self.state.get(str(session_id) if session_id else None)
        if session is None:
            sessions = self.state.list_sessions()
            session = sessions[0] if sessions else None
        return session

    def _file(self, name: str, content_type: str) -> None:
        path = WEB_DIR / name
        try:
            data = path.read_bytes()
        except OSError:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- GET ----------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        try:
            if path in {"/", "/index.html"}:
                self._file("index.html", "text/html; charset=utf-8")
            elif path == "/app.js":
                self._file("app.js", "application/javascript; charset=utf-8")
            elif path == "/style.css":
                self._file("style.css", "text/css; charset=utf-8")
            elif path == "/favicon.svg":
                self._file("favicon.svg", "image/svg+xml")
            elif path == "/api/health":
                self._json(200, {"ok": True, "version": VERSION})
            elif path == "/api/sessions":
                self._json(
                    200,
                    {
                        "sessions": [s.info() for s in self.state.list_sessions()],
                    },
                )
            elif path.startswith("/api/sessions/"):
                session = self.state.get(path.rsplit("/", 1)[-1])
                if session is None:
                    self._json(404, {"error": "session not found"})
                else:
                    self._json(200, session.snapshot())
            elif path == "/api/keyinfo":
                session = self._session(params, {})
                if session is None:
                    self._json(404, {"error": "session not found"})
                else:
                    self._json(200, session.key_info())
            elif path == "/api/models":
                session = self._session(params, {})
                choices = _collect_choices(session)
                self._json(
                    200,
                    {
                        "models": [_serialize_choice(c) for c in choices],
                        "current": session.config.model if session else "",
                    },
                )
            elif path == "/api/events":
                self._events(params)
            else:
                self._json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            try:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                return

    def _events(self, params: dict[str, Any]) -> None:
        session = self._session(params, {})
        if session is None:
            self._json(404, {"error": "session not found"})
            return
        q = session.subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        hello = {
            "type": "hello",
            "session_id": session.id,
            "busy": session.busy,
            "model": session.config.model,
            "context": session.last_context,
        }
        try:
            self.wfile.write(f"data: {json.dumps(hello, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    event = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(
                    f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
                )
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            session.unsubscribe(q)

    # -- POST ---------------------------------------------------------------------
    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            payload = self._body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        try:
            if path == "/api/sessions":
                session = self.state.create_session()
                self._json(200, {"session": session.info()})
            elif path == "/api/chat":
                session = self._session({}, payload)
                if session is None:
                    self._json(404, {"error": "session not found"})
                    return
                text = str(payload.get("text") or "")
                attachments, temp_paths, labels = _materialize_attachments(
                    session, payload.get("attachments") or []
                )
                if not text.strip() and not attachments:
                    self._json(400, {"error": "empty message"})
                    return
                if not session.submit_turn(text, attachments, temp_paths, labels):
                    # clean up uploads that will never be read
                    for p in temp_paths:
                        try:
                            p.unlink()
                        except OSError:
                            pass
                    self._json(409, {"error": "still working on the previous request"})
                    return
                self._json(202, {"ok": True, "session_id": session.id})
            elif path == "/api/stop":
                session = self._session({}, payload)
                self._json(200, {"ok": True, "stopped": bool(session and session.stop())})
            elif path == "/api/confirm":
                session = self._session({}, payload)
                ok = bool(
                    session
                    and session.resolve_confirm(
                        str(payload.get("id") or ""), bool(payload.get("allow"))
                    )
                )
                self._json(200, {"ok": ok})
            elif path == "/api/yolo":
                session = self._session({}, payload)
                if session is None:
                    self._json(404, {"error": "session not found"})
                    return
                enabled = bool(payload.get("enabled"))
                session.tools.yolo = enabled
                session.config.yolo = enabled
                self._json(200, {"ok": True, "yolo": enabled})
            elif path == "/api/model":
                self._set_model(payload)
            elif path == "/api/key":
                session = self._session({}, payload)
                if session is None:
                    self._json(404, {"error": "session not found"})
                elif session.busy:
                    self._json(409, {"error": "still working — stop first"})
                else:
                    ok, message = session.apply_key(
                        str(payload.get("api_key") or ""),
                        str(payload.get("base_url") or ""),
                        str(payload.get("model") or ""),
                        str(payload.get("name") or ""),
                    )
                    if not ok:
                        self._json(400, {"error": message})
                    else:
                        self._json(
                            200,
                            {
                                "ok": True,
                                "message": message,
                                "model": session.config.model,
                                "base_url": session.config.base_url or "",
                            },
                        )
            else:
                self._json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            try:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                return

    def _set_model(self, payload: dict[str, Any]) -> None:
        session = self._session({}, payload)
        if session is None:
            self._json(404, {"error": "session not found"})
            return
        if session.busy:
            self._json(409, {"error": "still working — stop first"})
            return
        model = str(payload.get("model") or "").strip()
        if not model:
            self._json(400, {"error": "model is required"})
            return
        choice = _resolve_choice(
            session,
            model,
            str(payload.get("provider") or ""),
            str(payload.get("source") or ""),
        )
        ok, message = session.apply_choice(choice)
        if ok:
            session.add_entry({"kind": "notice", "text": message, "style": "muted"})
            session.emit(
                {
                    "type": "model_changed",
                    "model": session.config.model,
                    "provider": choice.provider,
                }
            )
            try:
                session.last_context = session.agent.context_info()
            except Exception:
                pass
        self._json(200, {"ok": ok, "model": session.config.model})


def serve(config: Config, host: str = "127.0.0.1", port: int = 8765) -> None:
    state = ServerState(config)
    handler = type("Handler", (_Handler,), {"state": state})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    shown_host = "localhost" if host in {"127.0.0.1", "0.0.0.0", "::"} else host
    print(f"MarkizAgent web GUI: http://{shown_host}:{port}")
    print(f"Workspace: {config.workspace} · model: {config.model}")
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()

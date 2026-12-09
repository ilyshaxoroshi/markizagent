"""Model Context Protocol (MCP) client support for MarkizAgent.

Loads MCP server definitions from MarkizAgent config files and OpenCode's
config, connects to local (stdio) and remote (streamable HTTP) servers, and
exposes their tools as OpenAI function schemas under names of the form
``mcp__<server>__<tool>``.

This module deliberately does not import :mod:`markizagent.tools`, so it can be
used from any layer without a circular import.  Calls return :class:`MCPResult`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import signal
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # openai>=3 ships its http client as httpx2
    import httpx2 as httpx
except ImportError:  # pragma: no cover - older openai / plain httpx
    try:
        import httpx
    except ImportError:  # minimal installs: remote MCP disabled, stdio still works
        httpx = None  # type: ignore[assignment]

PROTOCOL_VERSION = "2024-11-05"
RESULT_LIMIT = 16_000
INIT_TIMEOUT = 20.0
REQUEST_TIMEOUT = 60.0
TOOL_TIMEOUT = 120.0
MAX_PAGES = 100

_ILLEGAL_NAME = re.compile(r"[^A-Za-z0-9_-]")
_VAR_RE = re.compile(r"\$\{([^}]+)\}|%([^%]+)%")


@dataclass
class MCPServerConfig:
    """Normalized definition of one MCP server."""

    name: str
    transport: str = "stdio"  # stdio | http
    command: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True


@dataclass
class MCPTool:
    """A tool published by an MCP server, with its global prefixed name."""

    prefixed_name: str
    server: str
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class MCPServerStatus:
    """Runtime status of one configured server."""

    name: str
    transport: str
    state: str  # connected | error | disabled | stopped
    tool_count: int = 0
    error: str | None = None


@dataclass
class MCPResult:
    """Result of an MCP tool call (same attributes as tools.ToolResult)."""

    ok: bool
    text: str

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.text


# ── Tolerant config loading ─────────────────────────────────────────────────

def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments plus trailing commas from JSONC."""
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
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    for attempt in (raw, _strip_jsonc(raw)):
        try:
            data = json.loads(attempt)
        except (json.JSONDecodeError, ValueError):
            continue
        return data if isinstance(data, dict) else None
    return None


def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _expand(value: str, workspace: Path) -> str:
    """Expand ${VAR}, %VAR%, ${workspaceFolder} and ${HOME} placeholders."""

    def replace(match: re.Match[str]) -> str:
        key = match.group(1) or match.group(2) or ""
        if key in ("workspaceFolder", "workspaceRoot"):
            return str(workspace)
        if key == "HOME":
            return str(Path.home())
        if key.startswith("env:"):
            key = key[4:]
        return os.environ.get(key, match.group(0))

    return _VAR_RE.sub(replace, value)


def _expand_map(values: Any, workspace: Path) -> dict[str, str]:
    if not isinstance(values, dict):
        return {}
    return {
        str(k): _expand(str(v), workspace)
        for k, v in values.items()
        if isinstance(v, (str, int, float, bool))
    }


def _config_files(workspace: Path) -> list[Path]:
    home = Path.home()
    # Later files override earlier ones; project files come after global files.
    return [
        home / ".markizagent" / "mcp.json",
        home / ".config" / "opencode" / "opencode.json",
        home / ".config" / "opencode" / "opencode.jsonc",
        workspace / ".markizagent" / "mcp.json",
        workspace / "opencode.json",
        workspace / "opencode.jsonc",
    ]


def _server_from_raw(name: str, raw: Any, workspace: Path) -> MCPServerConfig | None:
    if not isinstance(raw, dict):
        return None
    url_raw, command_raw = raw.get("url"), raw.get("command")
    kind = str(raw.get("type") or "").strip().lower()
    if url_raw or kind in {"remote", "http", "sse"}:
        url = _expand(str(url_raw), workspace).strip() if url_raw else ""
        if not url:
            return None
        return MCPServerConfig(
            name=name, transport="http", url=url,
            headers=_expand_map(raw.get("headers"), workspace),
            enabled=_as_bool(raw.get("enabled")),
        )
    if command_raw is None:
        return None
    if isinstance(command_raw, str):
        try:
            argv = shlex.split(command_raw, posix=os.name != "nt")
        except ValueError:
            argv = command_raw.split()
    elif isinstance(command_raw, (list, tuple)):
        argv = [str(part) for part in command_raw]
    else:
        return None
    argv = [_expand(part, workspace) for part in argv if str(part).strip()]
    if not argv:
        return None
    env_raw = raw.get("env") if isinstance(raw.get("env"), dict) else raw.get("environment")
    cwd_raw = raw.get("cwd")
    return MCPServerConfig(
        name=name, transport="stdio", command=argv,
        env=_expand_map(env_raw, workspace),
        cwd=_expand(str(cwd_raw), workspace) if cwd_raw else None,
        enabled=_as_bool(raw.get("enabled")),
    )


def _server_block(doc: dict[str, Any], opencode: bool) -> dict[str, Any]:
    if opencode:
        block = doc.get("mcp")
        if not isinstance(block, dict):
            return {}
        # OpenCode accepts both `mcp: {name: {...}}` and a wrapped
        # `mcp: {servers: {name: {...}}}` shape.
        nested = block.get("servers")
        return nested if isinstance(nested, dict) else block
    for key in ("servers", "mcp"):
        block = doc.get(key)
        if isinstance(block, dict):
            return block
    return {k: v for k, v in doc.items() if isinstance(v, dict)}  # direct format


def load_configs(workspace: Path | str) -> dict[str, MCPServerConfig]:
    """Load and merge MCP server definitions for *workspace*.

    Supports MarkizAgent's own format (``servers`` / ``mcp`` / direct map) and
    OpenCode's ``mcp`` object.  Project files override global files and later
    files override earlier ones, by server name.
    """
    workspace = Path(workspace).expanduser().resolve()
    merged: dict[str, MCPServerConfig] = {}
    for path in _config_files(workspace):
        if not path.is_file():
            continue
        doc = _read_json(path)
        if not doc:
            continue
        block = _server_block(doc, path.name.startswith("opencode."))
        for name, raw in block.items():
            if isinstance(name, str):
                config = _server_from_raw(name.strip(), raw, workspace)
                if config:
                    merged[config.name] = config
    return merged


# ── Tool naming ─────────────────────────────────────────────────────────────

def _slug(value: str, max_len: int) -> str:
    """Sanitize to [A-Za-z0-9_-] and truncate to *max_len* characters."""
    return (_ILLEGAL_NAME.sub("_", str(value)).strip("_") or "tool")[:max_len]


def _prefixed_name(server: str, tool: str) -> str:
    prefix = f"mcp__{_slug(server, 20)}__"
    return prefix + _slug(tool, max(1, 64 - len(prefix)))


# ── Shared client API ───────────────────────────────────────────────────────

class _BaseClient:
    def __init__(self, config: MCPServerConfig, version: str):
        self.config = config
        self.version = version
        self.tools_raw: list[dict[str, Any]] = []
        self._next_id = 0

    def _init_params(self) -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "MarkizAgent", "version": self.version},
        }

    async def _list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            params = {"cursor": cursor} if cursor else {}
            result = await self.request("tools/list", params, REQUEST_TIMEOUT)
            if not isinstance(result, dict):
                break
            page = result.get("tools")
            if isinstance(page, list):
                tools.extend(item for item in page if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                break
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        return await self.request(
            "tools/call", {"name": name, "arguments": arguments}, TOOL_TIMEOUT
        )

    async def connect(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def stop(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        raise NotImplementedError

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> Any:
        raise NotImplementedError


# ── Local stdio transport ───────────────────────────────────────────────────

class _StdioClient(_BaseClient):
    """Newline-delimited JSON-RPC client over a child process."""

    def __init__(self, config: MCPServerConfig, workspace: Path, version: str):
        super().__init__(config, version)
        self.workspace = workspace
        self.proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._closed = False
        self._write_lock = asyncio.Lock()
        self._stderr_tail: list[str] = []
        self._tasks: list[asyncio.Task[None]] = []

    def _spawn_args(self) -> list[str]:
        argv = list(self.config.command)
        if os.name == "nt" and argv:
            base = Path(argv[0]).name.lower()
            if base.endswith((".cmd", ".bat")) or base in {
                "npx", "npm", "pnpm", "yarn", "bunx", "cmd", "powershell",
            }:
                return ["cmd.exe", "/d", "/s", "/c", subprocess.list2cmdline(argv)]
        return argv

    async def connect(self) -> None:
        env = os.environ.copy()
        env.update(self.config.env)
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self._spawn_args(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.config.cwd or str(self.workspace),
                env=env,
                **kwargs,
            )
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Failed to start '{self.config.name}': {exc}") from exc
        assert self.proc.stdout and self.proc.stderr
        self._tasks = [
            asyncio.create_task(self._read_stdout()),
            asyncio.create_task(self._read_stderr()),
        ]
        await self.request("initialize", self._init_params(), INIT_TIMEOUT)
        await self.notify("notifications/initialized")
        self.tools_raw = await self._list_tools()

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except (OSError, RuntimeError):
                pass
            try:
                if os.name == "nt":
                    await asyncio.create_subprocess_exec(
                        "taskkill", "/F", "/T", "/PID", str(proc.pid),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except (OSError, ProcessLookupError):
                    pass
        self._fail_pending(f"MCP server '{self.config.name}' stopped")
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def _stderr_text(self) -> str:
        return "\n".join(self._stderr_tail[-20:])

    def _fail_pending(self, message: str) -> None:
        tail = self._stderr_text()
        if tail:
            message = f"{message}\nstderr: {tail}"
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(RuntimeError(message))
        self._pending.clear()

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict):
                    await self._handle_message(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            if not self._closed:
                self._fail_pending(
                    f"MCP server '{self.config.name}' exited unexpectedly"
                )

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self._stderr_tail = (self._stderr_tail + [text])[-20:]
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _handle_message(self, message: dict[str, Any]) -> None:
        msg_id, method = message.get("id"), message.get("method")
        if method is not None:
            # Request from the server: answer so it does not hang.
            if msg_id is not None:
                if method == "ping":
                    await self._send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
                else:
                    await self._send({
                        "jsonrpc": "2.0", "id": msg_id,
                        "error": {"code": -32601, "message": "Method not found"},
                    })
            return  # Notifications (no id) are ignored.
        if msg_id is None:
            return
        try:
            key = int(msg_id)
        except (TypeError, ValueError):
            return
        future = self._pending.pop(key, None)
        if future is None or future.done():
            return
        if message.get("error") is not None:
            error = message["error"]
            detail = error.get("message") if isinstance(error, dict) else str(error)
            future.set_exception(RuntimeError(f"MCP error: {detail or error}"))
        else:
            future.set_result(message.get("result"))

    async def _send(self, payload: dict[str, Any]) -> None:
        proc = self.proc
        if self._closed or proc is None or proc.stdin is None or proc.returncode is not None:
            raise RuntimeError(f"MCP server '{self.config.name}' is not running")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                proc.stdin.write(data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise RuntimeError(
                    f"MCP server '{self.config.name}' closed its stdin: {exc}"
                ) from exc

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._send(payload)

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> Any:
        if self._closed:
            raise RuntimeError(f"MCP server '{self.config.name}' is stopped")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        payload: dict[str, Any] = {
            "jsonrpc": "2.0", "id": request_id, "method": method,
        }
        if params is not None:
            payload["params"] = params
        try:
            await self._send(payload)
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(
                f"MCP server '{self.config.name}' timed out on {method} "
                f"after {timeout:.0f}s"
            ) from exc
        finally:
            self._pending.pop(request_id, None)


# ── Remote streamable HTTP transport ────────────────────────────────────────

def _parse_sse(text: str, request_id: Any) -> dict[str, Any] | None:
    """Return the JSON-RPC response matching *request_id* from an SSE body."""
    events: list[str] = []
    data_lines: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines = []
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        events.append("\n".join(data_lines))
    fallback: dict[str, Any] | None = None
    for payload in events:
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict):
                continue
            if item.get("id") == request_id:
                return item
            fallback = fallback or item
    return fallback


class _HttpClient(_BaseClient):
    """Minimal streamable HTTP JSON-RPC client."""

    def __init__(self, config: MCPServerConfig, version: str):
        super().__init__(config, version)
        self.client: httpx.AsyncClient | None = None
        self.session_id: str | None = None

    async def connect(self) -> None:
        if not self.config.url:
            raise RuntimeError(f"MCP server '{self.config.name}' has no url")
        if httpx is None:
            raise RuntimeError(
                f"MCP server '{self.config.name}' needs the httpx package "
                "(pip install httpx)"
            )
        self.client = httpx.AsyncClient(follow_redirects=True)
        await self.request("initialize", self._init_params(), INIT_TIMEOUT)
        await self.notify("notifications/initialized")
        self.tools_raw = await self._list_tools()

    async def stop(self) -> None:
        if self.client is not None:
            try:
                await self.client.aclose()
            except Exception:
                pass
            self.client = None

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._post(payload, REQUEST_TIMEOUT)

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> Any:
        self._next_id += 1
        request_id = self._next_id
        payload: dict[str, Any] = {
            "jsonrpc": "2.0", "id": request_id, "method": method,
        }
        if params is not None:
            payload["params"] = params
        response = await self._post(payload, timeout)
        if response is None:
            raise RuntimeError(
                f"MCP server '{self.config.name}' returned an empty response "
                f"to {method}"
            )
        if response.get("id") not in (None, request_id):
            raise RuntimeError(
                f"MCP server '{self.config.name}' returned a mismatched "
                f"response id for {method}"
            )
        if response.get("error") is not None:
            error = response["error"]
            detail = error.get("message") if isinstance(error, dict) else str(error)
            raise RuntimeError(f"MCP error: {detail or error}")
        return response.get("result")

    async def _post(
        self, payload: dict[str, Any], timeout: float
    ) -> dict[str, Any] | None:
        if self.client is None:
            raise RuntimeError(f"MCP server '{self.config.name}' is stopped")
        assert self.config.url
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        headers.update(self.config.headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        try:
            response = await self.client.post(
                self.config.url, json=payload, headers=headers, timeout=timeout
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"MCP HTTP request to '{self.config.name}' failed: {exc}"
            ) from exc

        session = response.headers.get("mcp-session-id")
        if session:
            self.session_id = session
        request_id = payload.get("id")
        if response.status_code >= 400:
            hint = ""
            if response.status_code in (404, 405, 406, 415):
                hint = " (the endpoint may require legacy SSE transport)"
            raise RuntimeError(
                f"MCP server '{self.config.name}' returned HTTP "
                f"{response.status_code}{hint}"
            )
        if request_id is None:
            return None

        body = response.text.strip()
        if "text/event-stream" in response.headers.get("content-type", "").lower() \
                or body.startswith(("event:", "data:")):
            message = _parse_sse(body, request_id)
            if message is None:
                raise RuntimeError(
                    f"MCP server '{self.config.name}' returned no matching SSE "
                    "response (legacy SSE transport may be required)"
                )
            return message
        if not body:
            return None
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"MCP server '{self.config.name}' returned invalid JSON"
            ) from exc
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id") == request_id:
                    return item
            return next((i for i in data if isinstance(i, dict)), None)
        return data if isinstance(data, dict) else None


# ── Result formatting ───────────────────────────────────────────────────────

def _clip(text: str, limit: int = RESULT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


def _format_result(result: Any) -> tuple[bool, str]:
    if not isinstance(result, dict):
        return True, _clip(str(result))
    is_error = bool(result.get("isError"))
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            kind = item.get("type")
            if kind == "text":
                parts.append(str(item.get("text", "")))
            elif kind in ("image", "audio"):
                mime = item.get("mimeType") or kind
                size = len(str(item.get("data") or ""))
                parts.append(f"[{kind} {mime}, {size} base64 chars]")
            elif kind == "resource":
                resource = item.get("resource") or {}
                if isinstance(resource, dict):
                    if resource.get("text") is not None:
                        parts.append(str(resource["text"]))
                    else:
                        parts.append(
                            f"[resource {resource.get('uri', '')} "
                            f"({resource.get('mimeType', 'unknown')})]"
                        )
                else:
                    parts.append(str(resource))
            elif kind == "resource_link":
                name = item.get("name") or item.get("title") or "resource"
                parts.append(f"[resource {name}: {item.get('uri', '')}]")
            else:
                try:
                    parts.append(json.dumps(item, ensure_ascii=False))
                except (TypeError, ValueError):
                    parts.append(str(item))
    structured = result.get("structuredContent")
    if structured is not None:
        try:
            rendered = json.dumps(structured, ensure_ascii=False)
        except (TypeError, ValueError):
            rendered = str(structured)
        if rendered and rendered not in "\n".join(parts):
            parts.append(rendered)
    text = "\n".join(part for part in parts if part)
    if not text:
        try:
            text = json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(result)
    return (not is_error), _clip(text)


# ── Manager ─────────────────────────────────────────────────────────────────

class MCPManager:
    """Lifecycle manager for all configured MCP servers."""

    def __init__(self, workspace: Path | str, version: str = "1.8.0"):
        self.workspace = Path(workspace).expanduser().resolve()
        self.version = version
        self.configs: dict[str, MCPServerConfig] = {}
        self.clients: dict[str, _BaseClient] = {}
        self.tools: list[MCPTool] = []
        self._index: dict[str, tuple[str, str]] = {}
        self._statuses: dict[str, MCPServerStatus] = {}
        self._started = False

    @property
    def tool_count(self) -> int:
        return len(self.tools)

    async def start(self) -> None:
        """Load configs and connect all enabled servers concurrently."""
        if self._started:
            return
        self._started = True
        self.configs = load_configs(self.workspace)
        self.clients, self.tools, self._index, self._statuses = {}, [], {}, {}
        if not self.configs:
            return
        for config in self.configs.values():
            self._statuses[config.name] = MCPServerStatus(
                config.name, config.transport,
                "disabled" if not config.enabled else "stopped",
            )

        async def connect_one(config: MCPServerConfig) -> None:
            if not config.enabled:
                return
            if config.transport == "http":
                client: _BaseClient = _HttpClient(config, self.version)
            else:
                client = _StdioClient(config, self.workspace, self.version)
            self.clients[config.name] = client
            status = self._statuses[config.name]
            try:
                await client.connect()
            except Exception as exc:  # one bad server must not break the rest
                status.state, status.error = "error", str(exc)
                try:
                    await client.stop()
                except Exception:
                    pass
                return
            status.state, status.error = "connected", None

        enabled = [c for c in self.configs.values() if c.enabled]
        if enabled:
            await asyncio.gather(*(connect_one(c) for c in enabled))
        self._build_tools()

    def _build_tools(self) -> None:
        used: set[str] = set()
        tools: list[MCPTool] = []
        index: dict[str, tuple[str, str]] = {}
        for server in sorted(self.clients):
            status = self._statuses.get(server)
            raw_tools = sorted(
                self.clients[server].tools_raw,
                key=lambda item: str(item.get("name") or ""),
            )
            count = 0
            for raw in raw_tools:
                if not isinstance(raw, dict):
                    continue
                name = str(raw.get("name") or "").strip()
                if not name:
                    continue
                base = _prefixed_name(server, name)
                candidate, suffix = base, 2
                while candidate in used:
                    tail = f"_{suffix}"
                    candidate = base[: 64 - len(tail)] + tail
                    suffix += 1
                used.add(candidate)
                schema = raw.get("inputSchema")
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}
                description = str(raw.get("description") or "").strip()
                description = (
                    f"[MCP {server}] {description}" if description
                    else f"[MCP {server}] Tool '{name}'"
                )
                tools.append(MCPTool(
                    candidate, server, name, description, schema,
                ))
                index[candidate] = (server, name)
                count += 1
            if status is not None:
                status.tool_count = count
        self.tools, self._index = tools, index

    def schemas(self) -> list[dict[str, Any]]:
        """Return OpenAI ``tools`` entries for every discovered MCP tool."""
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.prefixed_name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                },
            }
            for tool in self.tools
        ]

    async def call(self, prefixed_name: str, arguments: dict[str, Any]) -> MCPResult:
        """Invoke an MCP tool by its prefixed name."""
        entry = self._index.get(prefixed_name)
        if entry is None:
            return MCPResult(False, f"Unknown MCP tool: {prefixed_name}")
        server, original = entry
        client = self.clients.get(server)
        if client is None:
            return MCPResult(False, f"MCP server '{server}' is not running")
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            result = await client.call_tool(original, arguments)
        except Exception as exc:  # report errors, never crash the agent
            return MCPResult(False, f"MCP tool '{prefixed_name}' failed: {exc}")
        ok, text = _format_result(result)
        return MCPResult(ok, text)

    def statuses(self) -> list[MCPServerStatus]:
        return [self._statuses[name] for name in sorted(self._statuses)]

    async def stop(self) -> None:
        """Terminate all servers and close HTTP clients."""
        clients = list(self.clients.values())
        self.clients, self.tools, self._index = {}, [], {}
        self._started = False
        if clients:
            await asyncio.gather(
                *(client.stop() for client in clients), return_exceptions=True
            )
        for status in self._statuses.values():
            if status.state == "connected":
                status.state = "stopped"

    async def reload(self) -> None:
        """Stop everything and load/connect again."""
        await self.stop()
        await self.start()


__all__ = [
    "MCPManager", "MCPResult", "MCPServerConfig", "MCPServerStatus",
    "MCPTool", "load_configs",
]

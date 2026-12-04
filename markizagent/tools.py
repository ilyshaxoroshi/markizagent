"""File-system and shell tools for MarkizAgent.

Every operation is confined to the configured workspace. Destructive actions
(delete_file, run_command) ask the UI for confirmation unless yolo mode is on.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from .mcp import MCPManager

MAX_READ_CHARS = 24_000
MAX_TOOL_RESULT = 16_000
MAX_SEARCH_HITS = 80

ConfirmFn = Callable[[str, str], Awaitable[bool]]


# ── Tool schemas (OpenAI function calling) ──────────────────────────────────

SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List files and folders in a directory (relative to the workspace).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path, default '.'"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file. Returns content with line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path relative to workspace"},
                    "start_line": {"type": "integer", "description": "First line (1-based, optional)"},
                    "end_line": {"type": "integer", "description": "Last line (inclusive, optional)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create a file or fully overwrite it with new content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_file",
            "description": "Append text to the end of a file, creating it if missing.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact snippet in a file. old_text must match exactly once unless replace_all is true.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                    "replace_all": {"type": "boolean", "default": False},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Delete a file or an empty directory (requires confirmation).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_file",
            "description": "Move or rename a file or directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "src": {"type": "string"},
                    "dst": {"type": "string"},
                },
                "required": ["src", "dst"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "make_dir",
            "description": "Create a directory (parents included).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search",
            "description": "Search file contents recursively with a plain-text or regex pattern.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "description": "Start directory, default '.'"},
                    "glob": {"type": "string", "description": "File filter, e.g. '*.py'"},
                    "regex": {"type": "boolean", "default": False},
                    "case_sensitive": {"type": "boolean", "default": False},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command in the workspace (requires confirmation). Prefer short, non-interactive commands.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "number", "description": "Seconds, default 120"},
                },
                "required": ["command"],
            },
        },
    },
]


# ── Result helpers ──────────────────────────────────────────────────────────

@dataclass
class ToolResult:
    ok: bool
    text: str

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.text


def _clip(text: str, limit: int = MAX_TOOL_RESULT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n} B"


class Tools:
    def __init__(self, workspace: Path, confirm: ConfirmFn | None = None, yolo: bool = False):
        self.workspace = workspace.resolve()
        self.confirm = confirm
        self.yolo = yolo
        self.calls = 0
        self.mcp: "MCPManager | None" = None

    def set_mcp(self, manager: "MCPManager | None") -> None:
        self.mcp = manager

    def schemas(self) -> list[dict[str, Any]]:
        """Base tools plus tools discovered from connected MCP servers."""
        if self.mcp is None:
            return SCHEMAS
        try:
            return [*SCHEMAS, *self.mcp.schemas()]
        except Exception:
            return SCHEMAS

    # -- path safety --------------------------------------------------------
    def _resolve(self, raw: str | None) -> Path:
        raw = (raw or ".").strip() or "."
        candidate = Path(raw)
        path = (candidate if candidate.is_absolute() else self.workspace / candidate).resolve()
        try:
            common = Path(os.path.commonpath([self.workspace, path]))
        except ValueError:
            common = None
        if common != self.workspace:
            raise PermissionError(
                f"Path '{raw}' is outside the workspace ({self.workspace}). Access denied."
            )
        return path

    def _rel(self, path: Path) -> str:
        try:
            return path.relative_to(self.workspace).as_posix() or "."
        except ValueError:
            return str(path)

    async def _ask(self, title: str, detail: str) -> bool:
        if self.yolo or self.confirm is None:
            return True
        return await self.confirm(title, detail)

    # -- dispatch -----------------------------------------------------------
    async def execute(self, name: str, arguments: dict[str, Any] | str | None) -> ToolResult:
        self.calls += 1
        args: dict[str, Any] = {}
        if isinstance(arguments, str):
            try:
                args = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError as exc:
                return ToolResult(False, f"Invalid JSON arguments: {exc}")
        elif isinstance(arguments, dict):
            args = arguments

        if name.startswith("mcp__"):
            if self.mcp is None:
                return ToolResult(False, f"MCP is not available for tool: {name}")
            result = await self.mcp.call(name, args)
            return ToolResult(bool(result.ok), str(result.text))

        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return ToolResult(False, f"Unknown tool: {name}")
        try:
            return await handler(**args)
        except TypeError as exc:
            return ToolResult(False, f"Bad arguments for {name}: {exc}")
        except PermissionError as exc:
            return ToolResult(False, str(exc))
        except Exception as exc:  # never crash the agent loop
            return ToolResult(False, f"{type(exc).__name__}: {exc}")

    # -- tools --------------------------------------------------------------
    async def _tool_list_dir(self, path: str = ".") -> ToolResult:
        target = self._resolve(path)
        if not target.exists():
            return ToolResult(False, f"Directory not found: {path}")
        if not target.is_dir():
            return ToolResult(False, f"Not a directory: {path}")

        entries = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        lines = []
        for entry in entries[:500]:
            try:
                size = _human_size(entry.stat().st_size) if entry.is_file() else "dir"
            except OSError:
                size = "?"
            suffix = "/" if entry.is_dir() else ""
            lines.append(f"{entry.name}{suffix}  [{size}]")
        if not lines:
            return ToolResult(True, f"{self._rel(target)}/ is empty")
        header = f"{self._rel(target)}/"
        more = "" if len(entries) <= 500 else f"\n… and {len(entries) - 500} more"
        return ToolResult(True, header + "\n" + "\n".join(lines) + more)

    async def _tool_read_file(
        self, path: str, start_line: int | None = None, end_line: int | None = None
    ) -> ToolResult:
        target = self._resolve(path)
        if not target.exists():
            return ToolResult(False, f"File not found: {path}")
        if target.is_dir():
            return ToolResult(False, f"{path} is a directory; use list_dir")
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return ToolResult(False, f"{path} looks binary (not UTF-8 text)")
        except OSError as exc:
            return ToolResult(False, f"Cannot read {path}: {exc}")

        lines = text.splitlines()
        total = len(lines)
        start = max(1, int(start_line or 1))
        end = min(total, int(end_line or total))
        if start > total:
            return ToolResult(True, f"{path} has only {total} lines")
        chunk = lines[start - 1 : end]
        numbered = "\n".join(f"{i:>4} | {ln}" for i, ln in enumerate(chunk, start=start))
        body = _clip(numbered, MAX_READ_CHARS)
        note = ""
        if end < total:
            note = f"\n… showing lines {start}-{end} of {total}"
        return ToolResult(True, f"{self._rel(target)} ({total} lines)\n{body}{note}")

    async def _tool_write_file(self, path: str, content: str) -> ToolResult:
        target = self._resolve(path)
        if target.is_dir():
            return ToolResult(False, f"{path} is a directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        existed = target.exists()
        target.write_text(content, encoding="utf-8", newline="")
        lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        verb = "Overwrote" if existed else "Created"
        return ToolResult(True, f"{verb} {self._rel(target)} ({lines} lines, {_human_size(len(content.encode('utf-8')))} )")

    async def _tool_append_file(self, path: str, content: str) -> ToolResult:
        target = self._resolve(path)
        if target.is_dir():
            return ToolResult(False, f"{path} is a directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="") as fh:
            fh.write(content)
        return ToolResult(True, f"Appended {len(content)} chars to {self._rel(target)}")

    async def _tool_edit_file(
        self, path: str, old_text: str, new_text: str, replace_all: bool = False
    ) -> ToolResult:
        target = self._resolve(path)
        if not target.exists():
            return ToolResult(False, f"File not found: {path}")
        if target.is_dir():
            return ToolResult(False, f"{path} is a directory")
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return ToolResult(False, f"{path} is not UTF-8 text")

        count = text.count(old_text)
        if count == 0:
            return ToolResult(
                False,
                f"old_text not found in {path}. Read the file first and copy the snippet exactly.",
            )
        if count > 1 and not replace_all:
            return ToolResult(
                False,
                f"old_text appears {count} times in {path}. Add more context or pass replace_all=true.",
            )
        updated = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8", newline="")
        times = count if replace_all else 1
        return ToolResult(True, f"Updated {self._rel(target)} ({times} replacement{'s' if times != 1 else ''})")

    async def _tool_delete_file(self, path: str) -> ToolResult:
        target = self._resolve(path)
        if not target.exists():
            return ToolResult(False, f"Not found: {path}")
        if target == self.workspace:
            return ToolResult(False, "Refusing to delete the workspace root")
        if target.is_dir():
            if any(target.iterdir()):
                return ToolResult(False, f"{path} is a non-empty directory; delete its files individually")
        if not await self._ask("Delete", f"Delete {self._rel(target)}?"):
            return ToolResult(False, "Deletion cancelled by user")
        if target.is_dir():
            target.rmdir()
        else:
            target.unlink()
        return ToolResult(True, f"Deleted {self._rel(target)}")

    async def _tool_move_file(self, src: str, dst: str) -> ToolResult:
        source = self._resolve(src)
        dest = self._resolve(dst)
        if not source.exists():
            return ToolResult(False, f"Not found: {src}")
        if dest.exists():
            return ToolResult(False, f"Destination already exists: {dst}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(dest))
        return ToolResult(True, f"Moved {self._rel(source)} → {self._rel(dest)}")

    async def _tool_make_dir(self, path: str) -> ToolResult:
        target = self._resolve(path)
        existed = target.exists()
        target.mkdir(parents=True, exist_ok=True)
        return ToolResult(True, f"{'Already exists' if existed else 'Created'} {self._rel(target)}/")

    async def _tool_search(
        self,
        pattern: str,
        path: str = ".",
        glob: str | None = None,
        regex: bool = False,
        case_sensitive: bool = False,
    ) -> ToolResult:
        import re

        root = self._resolve(path)
        if not root.is_dir():
            return ToolResult(False, f"Not a directory: {path}")
        if not pattern:
            return ToolResult(False, "Empty search pattern")

        flags = 0 if case_sensitive else re.IGNORECASE
        matcher: Callable[[str], bool]
        if regex:
            try:
                compiled = re.compile(pattern, flags)
            except re.error as exc:
                return ToolResult(False, f"Invalid regex: {exc}")
            matcher = lambda s: compiled.search(s) is not None  # noqa: E731
        elif case_sensitive:
            matcher = lambda s: pattern in s  # noqa: E731
        else:
            needle = pattern.lower()
            matcher = lambda s: needle in s.lower()  # noqa: E731

        hits: list[str] = []
        skipped_dirs = {".git", "__pycache__", ".venv", "node_modules", ".mypy_cache", "dist", "build"}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skipped_dirs and not d.startswith(".")]
            for filename in filenames:
                if glob and not fnmatch.fnmatch(filename, glob):
                    continue
                file_path = Path(dirpath) / filename
                try:
                    if file_path.stat().st_size > 2_000_000:
                        continue
                    with file_path.open("r", encoding="utf-8", errors="ignore") as fh:
                        for lineno, line in enumerate(fh, 1):
                            if matcher(line):
                                rel = self._rel(file_path)
                                hits.append(f"{rel}:{lineno}: {line.rstrip()[:200]}")
                                if len(hits) >= MAX_SEARCH_HITS:
                                    break
                except OSError:
                    continue
                if len(hits) >= MAX_SEARCH_HITS:
                    break
            if len(hits) >= MAX_SEARCH_HITS:
                break

        if not hits:
            return ToolResult(True, f"No matches for '{pattern}' in {self._rel(root)}/")
        head = f"{len(hits)} match{'es' if len(hits) != 1 else ''} for '{pattern}':\n"
        suffix = "\n… limit reached" if len(hits) >= MAX_SEARCH_HITS else ""
        return ToolResult(True, _clip(head + "\n".join(hits) + suffix))

    async def _tool_run_command(self, command: str, timeout: float = 120) -> ToolResult:
        if not command.strip():
            return ToolResult(False, "Empty command")
        if not await self._ask("Run command", command):
            return ToolResult(False, "Command cancelled by user")

        if sys.platform == "win32":
            argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
        else:
            argv = ["/bin/sh", "-lc", command]

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(self.workspace),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (OSError, ValueError) as exc:
            return ToolResult(False, f"Failed to start command: {exc}")

        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=max(1.0, float(timeout)))
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return ToolResult(False, f"Command timed out after {timeout:.0f}s")
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise

        text = (out or b"").decode("utf-8", errors="replace").strip()
        if not text:
            text = "(no output)"
        header = f"exit code {proc.returncode}\n"
        return ToolResult(proc.returncode == 0, _clip(header + text))

"""MarkizAgent — a terminal coding agent with an editorially quiet UI."""

from __future__ import annotations

import asyncio
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    ContentSwitcher,
    Input,
    Markdown,
    OptionList,
    Static,
    Tab,
    Tabs,
)
from textual.widgets.option_list import Option

from .agent import Agent
from . import voice
from .accounts import (
    PRESET_BY_ID,
    PRESETS,
    account_choices,
    account_for_base,
    builtin_choices,
    load_accounts,
    remove_account,
    save_account,
)
from .attachments import MAX_IMAGE_BYTES, Attachment, group_counts, human_size
from .config import (
    APP_NAME,
    VERSION,
    Config,
    build_config,
    load_instructions,
    load_prefs,
    save_prefs,
)
from .context import format_tokens, refresh_catalog
from .mcp import MCPManager
from .providers import (
    FREE_MODELS,
    Choice,
    fetch_endpoint_models,
    load_opencode_choices,
    provider_credentials,
)
from .tools import Tools

# ── palette: one warm accent, no gradients ─────────────────────────────────
BG = "#0c0c0e"
FG = "#e8e4db"
MUTED = "#8e897f"
FAINT = "#57534a"
RULE = "#242220"
EDGE = "#33302a"
ACCENT = "#e0a458"
OK = "#93b08a"
ERR = "#d5796a"

SPINNER_FRAMES = "|/-\\"

GRADIENT_FROM = "#f5f1e8"
GRADIENT_TO = "#e0a458"


def _blend_hex(start: str, end: str, amount: float) -> str:
    start = start.lstrip("#")
    end = end.lstrip("#")
    channels = []
    for index in range(0, 6, 2):
        a = int(start[index : index + 2], 16)
        b = int(end[index : index + 2], 16)
        channels.append(round(a + (b - a) * amount))
    return "#" + "".join(f"{channel:02x}" for channel in channels)

# ── splash: a 5-row wordmark, one accent ───────────────────────────────────
_GLYPHS = {
    "M": ["█   █", "██ ██", "█ █ █", "█   █", "█   █"],
    "A": [" ███ ", "█   █", "█████", "█   █", "█   █"],
    "R": ["████ ", "█   █", "████ ", "█  █ ", "█   █"],
    "K": ["█   █", "█  █ ", "███  ", "█  █ ", "█   █"],
    "I": ["█████", "  █  ", "  █  ", "  █  ", "█████"],
    "Z": ["█████", "   █ ", "  █  ", " █   ", "█████"],
    "G": [" ████", "█    ", "█  ██", "█   █", " ███ "],
    "E": ["█████", "█    ", "████ ", "█    ", "█████"],
    "N": ["█   █", "██  █", "█ █ █", "█  ██", "█   █"],
    "T": ["█████", "  █  ", "  █  ", "  █  ", "  █  "],
}
ART_LINES = [
    " ".join(_GLYPHS[letter][row] for letter in "MARKIZAGENT") for row in range(5)
]

TOOL_VERBS = {
    "write_file": "write",
    "append_file": "append",
    "edit_file": "edit",
    "delete_file": "delete",
    "move_file": "move",
    "make_dir": "mkdir",
    "read_file": "read",
    "list_dir": "list",
    "search": "search",
    "run_command": "run",
}
TOOL_MARKS = {
    "write_file": "+",
    "append_file": "+",
    "make_dir": "+",
    "edit_file": "~",
    "move_file": "~",
    "delete_file": "-",
    "read_file": "·",
    "list_dir": "·",
    "search": "·",
    "run_command": "$",
}


def tool_detail(name: str, args: dict[str, Any]) -> str:
    def clean(value: Any, limit: int = 90) -> str:
        text = str(value).replace("\r", " ").replace("\n", " ").strip()
        return text if len(text) <= limit else text[: limit - 1] + "…"

    if name == "move_file":
        return clean(f'{args.get("src", "?")} → {args.get("dst", "?")}')
    if name == "search":
        pattern = clean(args.get("pattern", ""), 50)
        where = args.get("path") or "."
        return f'"{pattern}" in {clean(where, 40)}'
    if name == "run_command":
        return clean(args.get("command", ""), 96)
    if "path" in args:
        return clean(args.get("path") or ".")
    if "src" in args:
        return clean(args.get("src"))
    return ""


def first_line(text: str, limit: int = 96) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[: limit - 1] + "…"


def clean_path(raw: str) -> Path:
    """Turn pasted/dragged text into a path, tolerating quotes and file:// URLs."""
    text = raw.strip()
    if text.startswith("file://"):
        text = unquote(text[len("file://") :])
        if re.match(r"^/[A-Za-z]:/", text):
            text = text[1:]
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1]
    return Path(text).expanduser()


@dataclass(frozen=True)
class AttachRow:
    """One line in the attach picker."""

    kind: str  # parent | dir | file | all | header | empty
    label: str
    path: Path | None = None
    size: int = 0
    mtime: float = 0.0


ATTACH_SORTS = ("date", "name", "type", "size")
ATTACH_BATCH_LIMIT = 100


@dataclass
class Session:
    """One tab: its own conversation, model config and transcript widget."""

    number: int
    config: Config
    agent: Agent
    chat: VerticalScroll
    title: str = ""
    title_source: str = "default"
    last_user_text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    turns: int = 0
    last_elapsed: float = 0.0
    last_stats: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    splash: Vertical | None = None
    splash_art: Static | None = None
    splash_name: Static | None = None
    created: float = field(default_factory=time.time)

    @property
    def tab_id(self) -> str:
        return f"tab-{self.number}"

    def display_title(self, limit: int = 24) -> str:
        title = self.title.strip() or f"session {self.number}"
        return title if len(title) <= limit else title[: limit - 1] + "…"


def _date_bucket(mtime: float) -> str:
    try:
        changed = datetime.fromtimestamp(mtime)
    except (OverflowError, OSError, ValueError):
        return "Older"
    today = datetime.now().date()
    age = (today - changed.date()).days
    if age <= 0:
        return "Today"
    if age == 1:
        return "Yesterday"
    if age < 7:
        return "This week"
    if age < 30:
        return "This month"
    if changed.year == today.year:
        return "This year"
    return "Older"


def _date_label(mtime: float) -> str:
    try:
        changed = datetime.fromtimestamp(mtime)
    except (OverflowError, OSError, ValueError):
        return ""
    today = datetime.now().date()
    age = (today - changed.date()).days
    if age <= 0:
        return changed.strftime("%H:%M")
    if age == 1:
        return "yesterday"
    if age < 7:
        return changed.strftime("%d.%m")
    if changed.year == today.year:
        return changed.strftime("%d.%m")
    return changed.strftime("%d.%m.%y")


# ── input with history ──────────────────────────────────────────────────────
class PromptInput(Input):
    BINDINGS = [
        Binding("up", "history_prev", show=False),
        Binding("down", "history_next", show=False),
    ]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.history: list[str] = []
        self._pos = 0

    def remember(self, value: str) -> None:
        if value and (not self.history or self.history[-1] != value):
            self.history.append(value)
        self._pos = len(self.history)

    async def on_event(self, event: events.Event) -> None:
        """Pasting (or dropping) a path attaches it instead of typing it."""
        if isinstance(event, events.Paste):
            handler = getattr(self.app, "attach_pasted_paths", None)
            if handler is not None and handler(event.text or ""):
                event.stop()
                return
        await super().on_event(event)

    def action_history_prev(self) -> None:
        if not self.history:
            return
        self._pos = max(0, self._pos - 1)
        self.value = self.history[self._pos]
        self.cursor_position = len(self.value)

    def action_history_next(self) -> None:
        if not self.history:
            return
        self._pos = min(len(self.history), self._pos + 1)
        self.value = "" if self._pos >= len(self.history) else self.history[self._pos]
        self.cursor_position = len(self.value)


# ── modals ──────────────────────────────────────────────────────────────────
class ConfirmScreen(ModalScreen[bool]):
    """Approval for destructive actions. Action word, not "Approve"."""

    def __init__(self, title: str, detail: str, action: str = "Continue") -> None:
        super().__init__()
        self._title = title
        self._detail = detail
        self._action = action

    def compose(self) -> ComposeResult:
        with Container(classes="dialog"):
            yield Static(self._title, classes="dialog-title")
            yield Static(self._detail, classes="dialog-body")
            with Horizontal(classes="dialog-actions"):
                yield Button("Cancel", id="cancel", variant="default")
                yield Button(self._action, id="approve", variant="error")

    @on(Button.Pressed, "#approve")
    def _approve(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(False)

    def on_key(self, event) -> None:  # noqa: ANN001
        if event.key == "escape":
            self.dismiss(False)


class HelpScreen(ModalScreen[None]):
    def compose(self) -> ComposeResult:
        with Container(classes="dialog dialog-help"):
            yield Static(self._help_text(), classes="help")
            with Horizontal(classes="dialog-actions"):
                yield Button("Close", id="close", variant="primary")

    @staticmethod
    def _help_text() -> Text:
        text = Text()
        text.append("markizagent\n", style=f"bold {FG}")
        text.append("A terminal coding agent. It reads, writes and runs things in the workspace.\n\n", style=MUTED)

        text.append("commands\n", style=f"bold {FG}")
        rows = [
            ("/help", "this help"),
            ("/models", "pick a model (free, OpenCode sync and endpoint)"),
            ("/model <id>", "set a model id directly"),
            ("/voice", "record a prompt with the microphone"),
            ("/new", "open a new session tab"),
            ("/close", "close the current tab"),
            ("/compact", "summarize the conversation into a detailed checkpoint"),
            ("/context", "context window, tokens and cost"),
            ("/mcp", "MCP servers and tools (/mcp reload to reconnect)"),
            ("/init", "create AGENTS.md with project instructions"),
            ("/memory", "show loaded AGENTS.md / MARKIZ.md files"),
            ("@file", "include a file in the next message"),
            ("/attach <path>", "attach a file to the next message"),
            ("/unattach", "clear attached files"),
            ("/clear", "clear the screen"),
            ("/tools", "list the tools it can use"),
            ("/yolo", "toggle confirmations for delete and shell"),
            ("/about", "workspace, model, endpoint, counters"),
            ("/quit", "exit"),
        ]
        for command, description in rows:
            text.append(f"  {command:<16}", style=ACCENT)
            text.append(f"{description}\n", style=MUTED)

        text.append("\nkeys\n", style=f"bold {FG}")
        keys = [
            ("enter", "send"),
            ("up / down", "prompt history"),
            ("ctrl+o", "attach files (native picker on Windows)"),
            ("ctrl+shift+o", "attach via the built-in browser (folders, sorting)"),
            ("esc", "stop the reply / clear attachments"),
            ("f2", "model picker"),
            ("f3", "providers (optional; OpenCode keys are reused)"),
            ("f4", "real-time voice input (microphone)"),
            ("f1", "this help"),
            ("ctrl+l", "clear"),
            ("ctrl+q", "quit"),
        ]
        for key, description in keys:
            text.append(f"  {key:<16}", style=ACCENT)
            text.append(f"{description}\n", style=MUTED)
        return text

    @on(Button.Pressed, "#close")
    def _close(self) -> None:
        self.dismiss(None)

    def on_key(self, event) -> None:  # noqa: ANN001
        if event.key == "escape":
            self.dismiss(None)


class AttachScreen(ModalScreen["list[Path] | None"]):
    """Browse for files to attach. Select folders to attach their contents."""

    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+s", "cycle_sort", "Sort", show=False, priority=True),
        Binding("ctrl+r", "reverse_sort", "Reverse", show=False, priority=True),
        Binding("ctrl+d", "attach_folder", "Attach folder", show=False, priority=True),
    ]

    def __init__(self, start: Path) -> None:
        super().__init__()
        self._cwd = start
        self._dirs: list[AttachRow] = []
        self._files: list[AttachRow] = []
        self._rows: list[AttachRow] = []
        self._truncated = False

        prefs = load_prefs()
        saved_sort = prefs.get("attach_sort")
        self._sort = saved_sort if saved_sort in ATTACH_SORTS else "date"
        saved_desc = prefs.get("attach_sort_desc")
        self._desc = saved_desc if isinstance(saved_desc, bool) else True

    def compose(self) -> ComposeResult:
        with Container(classes="dialog dialog-attach"):
            with Horizontal(classes="dialog-head"):
                yield Static("Attach files", classes="dialog-title")
                yield Static("esc", classes="hint")
            yield Input(placeholder="  Type a path, or pick a file below", id="attach-path")
            yield OptionList(id="attach-list")
            yield Static("", id="attach-status", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#attach-path", Input).focus()
        self._navigate(self._cwd)

    # -- directory loading --------------------------------------------------
    def _navigate(self, directory: Path) -> None:
        try:
            resolved = directory.expanduser().resolve()
            if not resolved.is_dir():
                self._set_status(f"not a directory: {resolved}", ERR)
                return
            children = list(resolved.iterdir())
        except OSError as exc:
            self._set_status(f"{type(exc).__name__}: {exc}", ERR)
            return

        self._cwd = resolved
        self._truncated = len(children) > 400
        dirs: list[AttachRow] = []
        files: list[AttachRow] = []
        for child in children[:400]:
            try:
                changed = child.stat()
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                dirs.append(
                    AttachRow("dir", child.name + "/", child, 0, changed.st_mtime)
                )
            else:
                files.append(
                    AttachRow("file", child.name, child, changed.st_size, changed.st_mtime)
                )

        self._dirs = sorted(dirs, key=lambda row: row.label.casefold())
        self._files = files
        self._rebuild()
        self.query_one("#attach-path", Input).value = ""

    def _sorted_files(self) -> list[AttachRow]:
        def key(row: AttachRow) -> Any:
            if self._sort == "name":
                return row.label.casefold()
            if self._sort == "type":
                return (Path(row.label).suffix.lower(), row.label.casefold())
            if self._sort == "size":
                return row.size
            return row.mtime

        return sorted(self._files, key=key, reverse=self._desc)

    def _sort_label(self) -> str:
        if self._sort == "date":
            return "date (newest)" if self._desc else "date (oldest)"
        if self._sort == "name":
            return "name Z-A" if self._desc else "name A-Z"
        if self._sort == "type":
            return "type Z-A" if self._desc else "type A-Z"
        return "size large-first" if self._desc else "size small-first"

    def _preferred_index(self, keep: Path | None = None) -> int:
        if keep is not None:
            for index, row in enumerate(self._rows):
                if row.path == keep and row.kind in {"dir", "file"}:
                    return index
        for index, row in enumerate(self._rows):
            if row.kind == "file":
                return index
        for index, row in enumerate(self._rows):
            if row.kind in {"dir", "all"}:
                return index
        return 0

    def _rebuild(self, keep: Path | None = None) -> None:
        rows: list[AttachRow] = []
        if self._cwd.parent != self._cwd:
            rows.append(AttachRow("parent", "..", self._cwd.parent))

        files = self._sorted_files()
        if files:
            rows.append(AttachRow("all", f"+  attach all {len(files)} files here"))

        if self._sort == "date":
            bucket: str | None = None
            for file in files:
                file_bucket = _date_bucket(file.mtime)
                if file_bucket != bucket:
                    rows.append(AttachRow("header", file_bucket))
                    bucket = file_bucket
                rows.append(file)
        elif files:
            rows.append(AttachRow("header", "files"))
            rows.extend(files)

        if self._dirs:
            if files:
                rows.append(AttachRow("header", "folders"))
            rows.extend(self._dirs)

        if self._truncated:
            rows.append(AttachRow("header", "… more items not shown"))
        if len(rows) == 0 or (len(rows) == 1 and rows[0].kind == "parent"):
            rows.append(AttachRow("empty", "no files in this folder"))

        self._rows = rows
        options: list[Option] = []
        for index, row in enumerate(rows):
            line = Text()
            if row.kind in {"header", "empty"}:
                line.append(f"  {row.label}", style=FAINT)
                options.append(Option(line, id=str(index), disabled=True))
            elif row.kind == "parent":
                line.append("  ..", style=MUTED)
                options.append(Option(line, id=str(index)))
            elif row.kind == "all":
                line.append(f"  {row.label}", style=ACCENT)
                options.append(Option(line, id=str(index)))
            elif row.kind == "dir":
                line.append(f"  {row.label}", style=ACCENT)
                line.append("   dir", style=FAINT)
                options.append(Option(line, id=str(index)))
            else:
                line.append(f"  {row.label}", style=FG)
                line.append(f"   {human_size(row.size)}", style=FAINT)
                stamp = _date_label(row.mtime)
                if stamp:
                    line.append(f"   {stamp}", style=FAINT)
                options.append(Option(line, id=str(index)))

        listing = self.query_one("#attach-list", OptionList)
        listing.clear_options()
        listing.add_options(options)
        listing.highlighted = self._preferred_index(keep)
        self._set_status()

    def _set_status(self, message: str | None = None, style: str = FAINT) -> None:
        status = Text()
        status.append(message or str(self._cwd), style=style)
        status.append("\n  sort ", style=FAINT)
        status.append(self._sort_label(), style=MUTED)
        status.append("   ctrl+s change   ctrl+r reverse", style=FAINT)
        status.append(
            "\n  enter open/attach   ctrl+d attach folder   up/down move   esc close",
            style=FAINT,
        )
        self.query_one("#attach-status", Static).update(status)

    # -- selection ----------------------------------------------------------
    def _activate(self, index: int) -> None:
        if not (0 <= index < len(self._rows)):
            return
        row = self._rows[index]
        if row.kind in {"header", "empty"}:
            return
        if row.kind in {"parent", "dir"}:
            if row.path is not None:
                self._navigate(row.path)
        elif row.kind == "all":
            self._attach_directory(self._cwd)
        elif row.kind == "file" and row.path is not None:
            self.dismiss([row.path])

    def _choose_highlighted(self) -> None:
        listing = self.query_one("#attach-list", OptionList)
        index = listing.highlighted
        if isinstance(index, int):
            self._activate(index)

    def _attach_directory(self, directory: Path) -> None:
        try:
            files = [path for path in directory.iterdir() if path.is_file()]
        except OSError as exc:
            self._set_status(f"{type(exc).__name__}: {exc}", ERR)
            return
        if not files:
            self._set_status(f"no files in {directory}", ERR)
            return
        if len(files) > ATTACH_BATCH_LIMIT:
            self._set_status(
                f"too many files ({len(files)}) — open the folder and pick some", ERR
            )
            return
        files.sort(key=lambda path: path.name.casefold())
        self.dismiss(files)

    def action_attach_folder(self) -> None:
        listing = self.query_one("#attach-list", OptionList)
        index = listing.highlighted
        if not isinstance(index, int) or not (0 <= index < len(self._rows)):
            return
        row = self._rows[index]
        if row.kind == "dir" and row.path is not None:
            self._attach_directory(row.path)
        elif row.kind == "all":
            self._attach_directory(self._cwd)
        else:
            self._set_status("select a folder to attach its files", ERR)

    def action_cycle_sort(self) -> None:
        current = self.query_one("#attach-list", OptionList).highlighted
        keep = None
        if isinstance(current, int) and 0 <= current < len(self._rows):
            keep = self._rows[current].path
        index = ATTACH_SORTS.index(self._sort)
        self._sort = ATTACH_SORTS[(index + 1) % len(ATTACH_SORTS)]
        self._desc = self._sort in {"date", "size"}
        self._save_sort()
        self._rebuild(keep)

    def action_reverse_sort(self) -> None:
        listing = self.query_one("#attach-list", OptionList)
        current = listing.highlighted
        keep = None
        if isinstance(current, int) and 0 <= current < len(self._rows):
            keep = self._rows[current].path
        self._desc = not self._desc
        self._save_sort()
        self._rebuild(keep)

    def _save_sort(self) -> None:
        prefs = load_prefs()
        prefs["attach_sort"] = self._sort
        prefs["attach_sort_desc"] = self._desc
        save_prefs(prefs)

    @on(Input.Submitted, "#attach-path")
    def _on_path(self, event: Input.Submitted) -> None:
        value = event.value.strip()
        if not value:
            self._choose_highlighted()
            return
        candidate = clean_path(value)
        if candidate.is_dir():
            self._navigate(candidate)
        elif candidate.is_file():
            self.dismiss([candidate])
        else:
            self._set_status(f"not found: {value}", ERR)

    @on(OptionList.OptionSelected, "#attach-list")
    def _on_option(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        try:
            index = int(event.option_id)
        except (TypeError, ValueError):
            return
        self._activate(index)

    def _move(self, delta: int) -> None:
        listing = self.query_one("#attach-list", OptionList)
        count = len(self._rows)
        if not count:
            return
        start = listing.highlighted if isinstance(listing.highlighted, int) else 0
        for step in range(1, count + 1):
            index = (start + delta * step) % count
            if self._rows[index].kind not in {"header", "empty"}:
                listing.highlighted = index
                return

    def on_key(self, event) -> None:  # noqa: ANN001
        if event.key in {"up", "down"}:
            self._move(-1 if event.key == "up" else 1)
            event.stop()

    def action_cancel(self) -> None:
        self.dismiss(None)


def _custom_provider_id(name: str, base_url: str) -> str:
    import hashlib

    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "provider"
    digest = hashlib.sha1(base_url.strip().lower().encode("utf-8")).hexdigest()[:6]
    return f"custom-{slug}-{digest}"


def pick_files_native(initial_dir: str) -> list[str]:
    """Native Windows file picker via Tk. Returns [] when cancelled."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        root.update()
        selected = filedialog.askopenfilenames(
            parent=root,
            title="Attach files",
            initialdir=initial_dir,
            filetypes=[
                ("All files", "*.*"),
                ("Images", "*.png *.jpg *.jpeg *.gif *.webp *.bmp *.tif *.tiff *.avif"),
                ("Videos", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"),
                ("Documents", "*.txt *.md *.pdf *.docx *.xlsx *.csv"),
            ],
        )
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return [str(path) for path in selected] if selected else []


class ProvidersScreen(ModalScreen["dict[str, Any] | None"]):
    """F3: add API keys for built-in and custom OpenAI-compatible providers."""

    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self._rows: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        with Container(classes="dialog dialog-providers"):
            with Horizontal(classes="dialog-head"):
                yield Static("Providers", classes="dialog-title")
                yield Static("esc", classes="hint")
            yield OptionList(id="provider-list")
            yield Static("", id="provider-status", classes="hint")

    def on_mount(self) -> None:
        self._rebuild()
        self.query_one("#provider-list", OptionList).focus()

    def _rebuild(self) -> None:
        accounts = load_accounts()
        active_base = (self.config.base_url or "").rstrip("/").lower()
        rows: list[dict[str, Any]] = []
        options: list[Option] = []

        for preset in PRESETS:
            account = accounts.get(preset.id) or {}
            opencode = provider_credentials(preset.id) or {}
            saved_key = str(account.get("api_key") or "").strip()
            opencode_key = str(opencode.get("api_key") or "").strip()
            base = str(account.get("base_url") or preset.base_url)
            model = str(
                account.get("model")
                or (
                    self.config.model
                    if base.rstrip("/").lower() == active_base
                    else (preset.models[0] if preset.models else "")
                )
            )
            is_active = base.rstrip("/").lower() == active_base
            rows.append(
                {
                    "id": preset.id,
                    "name": str(account.get("name") or preset.name),
                    "base_url": base,
                    "api_key": saved_key or opencode_key,
                    "key_source": "saved" if saved_key else ("opencode" if opencode_key else ""),
                    "model": model,
                    "needs_key": preset.needs_key,
                    "is_custom": False,
                    "has_account": bool(account),
                    "is_active": is_active,
                }
            )
            options.append(Option(self._provider_text(rows[-1]), id=str(len(rows) - 1)))

        for provider_id, account in accounts.items():
            if provider_id in PRESET_BY_ID:
                continue
            name = str(account.get("name") or provider_id)
            base = str(account.get("base_url") or "")
            rows.append(
                {
                    "id": provider_id,
                    "name": name,
                    "base_url": base,
                    "api_key": str(account.get("api_key") or ""),
                    "key_source": "saved",
                    "model": str(account.get("model") or ""),
                    "needs_key": False,
                    "is_custom": True,
                    "has_account": True,
                    "is_active": bool(base)
                    and base.rstrip("/").lower() == active_base,
                }
            )
            options.append(Option(self._provider_text(rows[-1]), id=str(len(rows) - 1)))

        rows.append(
            {
                "id": "",
                "name": "",
                "base_url": "",
                "api_key": "",
                "key_source": "",
                "model": "",
                "needs_key": False,
                "is_custom": True,
                "has_account": False,
                "is_active": False,
                "add": True,
            }
        )
        options.append(
            Option(Text("  +  Add custom provider", style=ACCENT), id=str(len(rows) - 1))
        )

        self._rows = rows
        listing = self.query_one("#provider-list", OptionList)
        listing.clear_options()
        listing.add_options(options)
        listing.highlighted = 0

        status = Text()
        status.append(f"{len(accounts)} saved", style=MUTED)
        status.append("   enter edit / add key   esc close", style=FAINT)
        status.append("\n  keys are stored locally in ~/.markizagent/accounts.json", style=FAINT)
        self.query_one("#provider-status", Static).update(status)

    def _provider_text(self, row: dict[str, Any]) -> Text:
        line = Text()
        line.append("  ")
        line.append(str(row["name"]), style=f"bold {FG}")
        base = str(row["base_url"]).split("://", 1)[-1].rstrip("/")
        if base:
            line.append(f"   {base}", style=FAINT)
        if row["is_active"]:
            line.append("   active", style=ACCENT)
        if row["key_source"] == "saved":
            line.append("   key saved", style=OK)
        elif row["key_source"] == "opencode":
            line.append("   opencode", style=MUTED)
        elif row["needs_key"]:
            line.append("   no key", style=FAINT)
        else:
            line.append("   local", style=FAINT)
        return line

    def _open_form(self, row: dict[str, Any]) -> None:
        self.app.push_screen(ProviderFormScreen(row), self._form_result)

    def _form_result(self, result: dict[str, Any] | None) -> None:
        if result is not None:
            self.dismiss(result)

    @on(OptionList.OptionSelected, "#provider-list")
    def _on_option(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        try:
            index = int(event.option_id)
        except (TypeError, ValueError):
            return
        if 0 <= index < len(self._rows):
            self._open_form(self._rows[index])

    def action_cancel(self) -> None:
        self.dismiss(None)


class ProviderFormScreen(ModalScreen["dict[str, Any] | None"]):
    """Add or edit the API key, endpoint and default model of one provider."""

    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("ctrl+d", "remove_key", "Remove key", show=False, priority=True),
    ]

    def __init__(self, provider: dict[str, Any]) -> None:
        super().__init__()
        self.provider = provider

    def compose(self) -> ComposeResult:
        title = str(self.provider.get("name") or "Add provider")
        with Container(classes="dialog dialog-provider"):
            with Horizontal(classes="dialog-head"):
                yield Static(title, classes="dialog-title")
                yield Static("esc", classes="hint")

            if self.provider.get("is_custom") and not self.provider.get("id"):
                yield Static("name", classes="field-label")
                yield Input(placeholder="  My provider", id="provider-name")

            yield Static("api key", classes="field-label")
            placeholder = "  sk-..."
            if self.provider.get("key_source") == "saved":
                placeholder = "  saved — leave empty to keep"
            elif self.provider.get("key_source") == "opencode":
                placeholder = "  from OpenCode — leave empty to keep"
            if not self.provider.get("needs_key"):
                placeholder = "  optional for local endpoints"
            yield Input(placeholder=placeholder, password=True, id="provider-key")

            yield Static("base url", classes="field-label")
            yield Input(value=str(self.provider.get("base_url") or ""), id="provider-base")

            yield Static("model", classes="field-label")
            yield Input(value=str(self.provider.get("model") or ""), id="provider-model")

            yield Static("", id="provider-error")
            yield Static(
                "  enter save   ctrl+d remove key   esc cancel",
                id="provider-hint",
                classes="hint",
            )

    def on_mount(self) -> None:
        try:
            if self.provider.get("is_custom") and not self.provider.get("id"):
                self.query_one("#provider-name", Input).focus()
                return
        except Exception:
            pass
        self.query_one("#provider-key", Input).focus()

    @on(Input.Submitted)
    def _submit(self, event: Input.Submitted) -> None:
        event.stop()
        self._save()

    def _field(self, field_id: str, fallback: str = "") -> str:
        try:
            return str(self.query_one(f"#{field_id}", Input).value).strip()
        except Exception:
            return fallback

    def _save(self) -> None:
        is_custom = bool(self.provider.get("is_custom"))
        name = (
            self._field("provider-name")
            if is_custom and not self.provider.get("id")
            else str(self.provider.get("name") or "")
        )
        base = self._field("provider-base", str(self.provider.get("base_url") or ""))
        model = self._field("provider-model", str(self.provider.get("model") or ""))
        key = self._field("provider-key") or str(self.provider.get("api_key") or "")
        needs_key = bool(self.provider.get("needs_key"))

        error = ""
        if not name:
            error = "provider name is required"
        elif not base.startswith(("http://", "https://")):
            error = "base url must start with http:// or https://"
        elif not model:
            error = "model is required"
        elif needs_key and not key:
            error = "api key is required"

        if error:
            self.query_one("#provider-error", Static).update(
                Text(f"  {error}", style=ERR)
            )
            return

        provider_id = str(self.provider.get("id") or "").strip()
        if not provider_id:
            provider_id = _custom_provider_id(name, base)

        self.dismiss(
            {
                "id": provider_id,
                "name": name,
                "base_url": base.rstrip("/"),
                "api_key": key,
                "model": model,
                "remove": False,
            }
        )

    def action_remove_key(self) -> None:
        if not self.provider.get("has_account"):
            self.query_one("#provider-error", Static).update(
                Text("  no saved key to remove", style=ERR)
            )
            return
        self.dismiss(
            {
                "id": str(self.provider.get("id") or ""),
                "name": str(self.provider.get("name") or ""),
                "remove": True,
            }
        )

    def action_cancel(self) -> None:
        self.dismiss(None)


class ModelPickerScreen(ModalScreen["Choice | None"]):
    """OpenCode-synced models and the models of the live endpoint."""

    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self._all: list[Choice] = []
        self._rows: list[Choice | None] = []
        self._live_count = 0
        self._live_error: str | None = None
        self._loading = True
        self._spin = 0
        self._spin_timer: Any = None

    def compose(self) -> ComposeResult:
        with Container(classes="dialog dialog-models"):
            with Horizontal(classes="dialog-head"):
                yield Static("Models", classes="dialog-title")
                yield Static("esc", classes="hint")
            yield Input(placeholder="  Filter, or type a model id and press enter", id="model-search")
            yield OptionList(id="model-list")
            yield Static("loading…", id="model-status", classes="hint")

    def on_mount(self) -> None:
        self._all = self._load_starting_choices()
        self._sort()
        self._rebuild()
        self.query_one("#model-search", Input).focus()
        self._spin_timer = self.set_interval(0.1, self._tick_spin)
        self._fetch_live()

    def _load_starting_choices(self) -> list[Choice]:
        choices = load_opencode_choices()
        seen = {choice.key for choice in choices}
        for supplier in (account_choices, builtin_choices):
            for choice in supplier():
                if choice.key in seen:
                    continue
                seen.add(choice.key)
                choices.append(choice)
        return choices

    def on_unmount(self) -> None:
        if self._spin_timer is not None:
            self._spin_timer.stop()
            self._spin_timer = None

    def _tick_spin(self) -> None:
        if not self._loading:
            if self._spin_timer is not None:
                self._spin_timer.stop()
                self._spin_timer = None
            return
        self._spin += 1
        self._set_status()

    @work(exclusive=True)
    async def _fetch_live(self) -> None:
        try:
            live = await fetch_endpoint_models(
                self.config.base_url, self.config.api_key, self._provider_name()
            )
        except Exception as exc:
            self._live_error = f"{type(exc).__name__}: {exc}"
            self._loading = False
            self._set_status()
            return

        known = {c.key for c in self._all}
        for choice in live:
            if choice.key not in known:
                self._all.append(choice)
                known.add(choice.key)
        self._live_count = len(live)
        self._loading = False
        self._sort()
        self._rebuild()

    def _provider_name(self) -> str:
        prefs = load_prefs()
        if prefs.get("opencode_provider"):
            return str(prefs.get("provider") or prefs["opencode_provider"])
        return "endpoint"

    def _sort(self) -> None:
        order = {"free": 0, "opencode": 1, "account": 2, "builtin": 3, "manual": 4, "live": 5}
        free_order = {model: index for index, (model, _label) in enumerate(FREE_MODELS)}

        def key(choice: Choice) -> tuple[int, int, str, str]:
            if choice.source == "free":
                return (0, free_order.get(choice.model, 999), "", "")
            return (
                order.get(choice.source, 6),
                0,
                choice.provider.lower(),
                choice.label.lower(),
            )

        self._all.sort(key=key)

    def _rebuild(self) -> None:
        query = self.query_one("#model-search", Input).value.strip()
        needle = query.lower()
        pool = [c for c in self._all if c.model and (not needle or needle in c.search_blob)]

        options: list[Option] = []
        rows: list[Choice | None] = []
        last_source: str | None = None

        def add_header(title: str) -> None:
            options.append(Option(Text(f" {title}", style=FAINT), disabled=True))
            rows.append(None)

        if query and not pool:
            add_header("manual")
            manual = Choice(
                model=query,
                label=query,
                provider=self._provider_name(),
                base_url=None,
                api_key=None,
                source="manual",
            )
            options.append(Option(self._row_text(manual), id=str(len(rows))))
            rows.append(manual)

        for choice in pool:
            if choice.source != last_source:
                add_header(
                    {
                        "free": "free models (OpenCode)",
                        "opencode": "opencode",
                        "account": "saved providers",
                        "builtin": "providers",
                        "manual": "manual",
                        "live": "endpoint",
                    }.get(choice.source, choice.source)
                )
                last_source = choice.source
            options.append(Option(self._row_text(choice), id=str(len(rows))))
            rows.append(choice)

        if not options:
            options.append(Option(Text("  nothing matches — type a model id", style=FAINT), disabled=True))
            rows.append(None)

        listing = self.query_one("#model-list", OptionList)
        listing.clear_options()
        listing.add_options(options)
        self._rows = rows
        first = next((i for i, row in enumerate(rows) if row is not None), None)
        listing.highlighted = first
        self._set_status()

    def _row_text(self, choice: Choice) -> Text:
        current = (
            choice.model == self.config.model
            and (choice.base_url or "") == (self.config.base_url or "")
        )
        line = Text()
        line.append("  ")
        line.append(choice.label, style=f"bold {FG}")
        if choice.model and choice.model != choice.label:
            line.append(f"   {choice.model}", style=MUTED)
        line.append(f"   {choice.provider}", style=FAINT)
        if choice.source == "free":
            line.append("   free", style=OK)
        if current:
            line.append("   current", style=ACCENT)
        return line

    def _set_status(self) -> None:
        status = Text()
        free = sum(1 for c in self._all if c.source == "free")
        synced = sum(1 for c in self._all if c.source == "opencode")
        if self._loading:
            frame = SPINNER_FRAMES[self._spin % len(SPINNER_FRAMES)]
            status.append(f"{frame} loading models…", style=MUTED)
        else:
            if free:
                status.append(f"{free} free", style=OK)
                status.append("   ", style="")
            status.append(f"{synced} opencode", style=MUTED)
            status.append(f"   {self._live_count} endpoint", style=FAINT)
            if self._live_error:
                status.append(f"   endpoint: {self._live_error[:52]}", style=ERR)
        status.append("\n  up/down move   enter select   esc close", style=FAINT)
        self.query_one("#model-status", Static).update(status)

    def _move(self, delta: int) -> None:
        listing = self.query_one("#model-list", OptionList)
        count = len(self._rows)
        if not count:
            return
        start = listing.highlighted if isinstance(listing.highlighted, int) else 0
        for step in range(1, count + 1):
            index = (start + delta * step) % count
            if self._rows[index] is not None:
                listing.highlighted = index
                return

    def _select(self) -> None:
        listing = self.query_one("#model-list", OptionList)
        index = listing.highlighted
        if isinstance(index, int) and 0 <= index < len(self._rows) and self._rows[index] is not None:
            self.dismiss(self._rows[index])
            return
        query = self.query_one("#model-search", Input).value.strip()
        if query:
            self.dismiss(
                Choice(model=query, label=query, provider=self._provider_name(), source="manual")
            )

    @on(Input.Changed, "#model-search")
    def _on_search(self, event: Input.Changed) -> None:
        self._rebuild()

    @on(Input.Submitted, "#model-search")
    def _on_submit(self, event: Input.Submitted) -> None:
        self._select()

    @on(OptionList.OptionSelected)
    def _on_option(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        try:
            index = int(event.option_id)
        except (TypeError, ValueError):
            return
        if 0 <= index < len(self._rows) and self._rows[index] is not None:
            self.dismiss(self._rows[index])

    def on_key(self, event) -> None:  # noqa: ANN001
        if event.key in {"up", "down"}:
            self._move(-1 if event.key == "up" else 1)
            event.stop()

    def action_cancel(self) -> None:
        self.dismiss(None)


# ── app ─────────────────────────────────────────────────────────────────────
class MarkizApp(App[None]):
    CSS_PATH = "app.tcss"
    TITLE = APP_NAME
    SUB_TITLE = "terminal coding agent"

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", show=False),
        Binding("ctrl+l", "clear_screen", "Clear", show=False),
        Binding("ctrl+n", "new_session", "New tab", show=False),
        Binding("ctrl+t", "new_session", "New tab", show=False),
        Binding("ctrl+w", "close_session", "Close tab", show=False),
        Binding("ctrl+tab", "next_session", "Next tab", show=False),
        Binding("ctrl+shift+tab", "prev_session", "Previous tab", show=False),
        Binding("ctrl+o", "attach_files", "Attach", show=False),
        Binding("ctrl+shift+o", "attach_files_browser", "Attach (browser)", show=False),
        Binding("escape", "escape_action", "Stop / clear", show=False),
        Binding("f2", "pick_model", "Models", show=False),
        Binding("f3", "pick_providers", "Providers", show=False),
        Binding("f4", "voice_input", "Voice", show=False),
        Binding("f1", "help", "Help", show=False),
    ]

    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self.tools = Tools(config.workspace, confirm=self._confirm, yolo=config.yolo)
        self.mcp = MCPManager(config.workspace, VERSION)
        self.tools.set_mcp(self.mcp)
        self._mcp_started = False
        self._mcp_starting = False
        self._catalog_refreshed = False
        self._session_counter = 0
        self._suppress_tab_activation = False
        self.sessions: list[Session] = []
        first = self._make_session(config)
        self.sessions.append(first)
        self.current = first

        # Active-session aliases. They are swapped when the user changes tabs.
        self.agent = first.agent
        self.config = first.config
        self.attachments = first.attachments
        self._splash = first.splash
        self._splash_art = first.splash_art
        self._splash_name = first.splash_name
        self._last_stats = first.last_stats
        self._last_elapsed = first.last_elapsed
        self._turns = first.turns

        self._gradient_phase = 0.0
        self._busy = False
        self._busy_since: float | None = None
        self._voice_busy = False
        self._voice_stop: threading.Event | None = None
        self._voice_prefix = ""
        self._voice_committed = ""
        self._spin_index = 0
        self._stream_text = ""
        self._md: Markdown | None = None
        self._render_timer: Any = None
        self._thinking: Static | None = None
        self._thinking_until: Any = None
        self._agent_worker: Any = None
        self._native_open = False
        self._answer_meta: dict[str, Any] | None = None
        self._answer_started = 0.0
        self._answer_role: Static | None = None
        self._current_tool_widget: Static | None = None
        self._current_tool_line: Text | None = None

    # -- sessions -----------------------------------------------------------
    def _make_session(self, config: Config | None = None) -> Session:
        number = self._session_counter + 1
        self._session_counter = number
        session_config = replace(config or self.config)
        chat = VerticalScroll(id=f"chat-{number}", classes="chat")
        agent = Agent(session_config, self.tools, self)  # type: ignore[arg-type]
        return Session(number=number, config=session_config, agent=agent, chat=chat)

    def _chat(self) -> VerticalScroll:
        return self.current.chat

    def _tab(self, session: Session) -> Tab:
        return Tab(session.display_title(), id=session.tab_id)

    def _sync_active_session(self) -> None:
        active = self.current
        active.attachments = self.attachments
        active.splash = self._splash
        active.splash_art = self._splash_art
        active.splash_name = self._splash_name
        active.last_stats = self._last_stats
        active.last_elapsed = self._last_elapsed
        active.turns = self._turns

    def _restore_active_session(self, session: Session) -> None:
        self.current = session
        self.agent = session.agent
        self.config = session.config
        self.attachments = session.attachments
        self._splash = session.splash
        self._splash_art = session.splash_art
        self._splash_name = session.splash_name
        self._last_stats = session.last_stats
        self._last_elapsed = session.last_elapsed
        self._turns = session.turns

    async def _activate_session(self, session: Session) -> None:
        if session is self.current:
            return
        self._sync_active_session()
        switcher = self.query_one("#session-content", ContentSwitcher)
        switcher.current = session.chat.id
        self._restore_active_session(session)
        tabs = self.query_one("#session-tabs", Tabs)
        tabs.active = session.tab_id
        self._update_header()
        self._update_attachment_bar()
        self._update_hint()
        if not session.chat.children:
            await self._render_welcome()
        self._scroll_chat()

    def _set_session_title(
        self,
        session: Session,
        text: str,
        source: str = "provisional",
        force: bool = False,
    ) -> None:
        if not force:
            if session.title_source == "manual":
                return
            if session.title_source == "ai" and source != "manual":
                return
        title = first_line(text, 24).strip().strip("\"'`")
        if not title:
            return
        session.title = title
        session.title_source = source
        try:
            self.query_one(f"#{session.tab_id}", Tab).label = session.display_title()
        except Exception:
            pass

    def _last_assistant_text(self, session: Session) -> str:
        for message in reversed(session.agent.messages):
            if message.get("role") != "assistant":
                continue
            content = message.get("content")
            if isinstance(content, list):
                pieces = [
                    str(block.get("text") or "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                content = " ".join(piece for piece in pieces if piece)
            text = str(content or "").strip()
            if text:
                return text
        return ""

    @work(exclusive=False, group="session-titles")
    async def _generate_ai_title(self, session: Session, user_text: str) -> None:
        """Ask the model for a short session title, like OpenCode does."""
        if session.title_source not in {"default", "provisional"}:
            return
        fallback = first_line(user_text, 32).strip().strip("\"'`")
        if not fallback:
            return
        reply = self._last_assistant_text(session)
        title = ""
        try:
            request = {
                "model": (
                    os.environ.get("MARKIZ_TITLE_MODEL")
                    or os.environ.get("MARKIZ_SMALL_MODEL")
                    or session.config.model
                ),
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You name coding sessions. Reply with only a concise title: "
                            "2-5 words, at most 40 characters, no quotes, no trailing "
                            "punctuation. Use the same language as the user."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"User request:\n{user_text[:2400]}"
                            + (f"\n\nAssistant reply:\n{reply[:1200]}" if reply else "")
                        ),
                    },
                ],
                "temperature": 0.2,
                "max_tokens": 40,
                "stream": False,
            }
            response = await session.agent.client.chat.completions.create(**request)
            if response.choices:
                title = str(response.choices[0].message.content or "").strip()
        except Exception:
            title = ""
        title = title.splitlines()[0].strip() if title else ""
        title = title.strip("\"'`# ").rstrip(".!?,;:")
        if len(title) > 40:
            title = title[:39].rstrip() + "…"
        if not title or title.lower() in {"new session", "session", "untitled"}:
            title = fallback
            self._set_session_title(session, title, source="provisional", force=True)
        else:
            self._set_session_title(session, title, source="ai", force=True)

    async def _new_session(self) -> None:
        session = self._make_session()
        self.sessions.append(session)
        tabs = self.query_one("#session-tabs", Tabs)
        await tabs.add_tab(self._tab(session), before="new-tab-tab")
        switcher = self.query_one("#session-content", ContentSwitcher)
        await switcher.add_content(session.chat, set_current=True)
        await self._activate_session(session)
        self.query_one("#prompt", PromptInput).focus()
        await self._render_welcome()
        self._update_header()
        self._update_attachment_bar()
        self._update_hint()

    async def _close_current_session(self) -> None:
        if self._busy:
            await self._add_notice("finish or stop the current reply before closing a tab", ACCENT)
            return
        if len(self.sessions) <= 1:
            await self._reset_current_session()
            return
        index = self.sessions.index(self.current)
        closing = self.current
        self.sessions.remove(closing)
        self._suppress_tab_activation = True
        try:
            try:
                await self.query_one("#session-tabs", Tabs).remove_tab(closing.tab_id)
            except Exception:
                pass
            try:
                await closing.chat.remove()
            except Exception:
                pass
            target = self.sessions[min(index, len(self.sessions) - 1)]
            self.current = target
            self._restore_active_session(target)
            self.query_one("#session-content", ContentSwitcher).current = target.chat.id
            self.query_one("#session-tabs", Tabs).active = target.tab_id
            # Let Textual deliver any tab-removal activation event while the
            # guard is still up; otherwise the "+" tab can start a new session.
            await asyncio.sleep(0)
        finally:
            self._suppress_tab_activation = False
        self._update_header()
        self._update_attachment_bar()
        self._update_hint()
        self.query_one("#prompt", PromptInput).focus()
        self._scroll_chat()

    async def _reset_current_session(self) -> None:
        self.agent.reset()
        self._turns = 0
        self._last_elapsed = 0.0
        self._last_stats = {}
        self.current.context = {}
        self.current.title = ""
        self.current.title_source = "default"
        self.current.last_user_text = ""
        self._splash = None
        self._splash_art = None
        self._splash_name = None
        self.current.chat.remove_children()
        try:
            self.query_one(f"#{self.current.tab_id}", Tab).label = self.current.display_title()
        except Exception:
            pass
        await self._render_welcome()
        self._update_header()

    # -- layout -------------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Tabs(
            self._tab(self.current),
            Tab("+", id="new-tab-tab"),
            id="session-tabs",
            active=self.current.tab_id,
        )
        with Horizontal(id="header-top"):
            yield Static(id="brand")
            yield Static(id="state")
        with Horizontal(id="header-sub"):
            yield Static(id="path")
            yield Static(id="meta")
        with ContentSwitcher(id="session-content", initial=self.current.chat.id):
            yield self.current.chat
        yield Static(id="attachment-bar")
        with Horizontal(id="input-row"):
            yield Static("›", id="caret")
            yield PromptInput(placeholder=" Message markizagent  ·  enter to send", id="prompt")
            attach = Static("+ attach", id="attach-btn")
            attach.tooltip = "Attach files (ctrl+o)"
            yield attach
            stop = Static("■ stop", id="stop-btn")
            stop.tooltip = "Stop generating (esc)"
            yield stop
        with Horizontal(id="hint-row"):
            yield Static(id="hint")
            yield Static(id="approvals")

    async def on_mount(self) -> None:
        self._update_header()
        self._update_hint()
        self._update_attachment_bar()
        await self._render_welcome()
        self.query_one("#prompt", PromptInput).focus()
        self.set_interval(0.1, self._tick)
        self._start_mcp()
        self._refresh_model_catalog()

    async def on_unmount(self) -> None:
        try:
            await self.mcp.stop()
        except Exception:
            pass

    @work(exclusive=True)
    async def _start_mcp(self) -> None:
        if self._mcp_starting:
            return
        self._mcp_starting = True
        try:
            await self.mcp.start()
        finally:
            self._mcp_starting = False
            self._mcp_started = True
        count = len(self.mcp.schemas())
        if count:
            await self._add_notice(f"MCP ready  ·  {count} tool{'s' if count != 1 else ''}", MUTED)
        else:
            failed = [s for s in self.mcp.statuses() if s.state == "error"]
            if failed:
                await self._add_notice(
                    f"MCP: {len(failed)} server(s) failed — /mcp for details", ACCENT
                )

    @work(thread=True, exclusive=True)
    def _refresh_model_catalog(self) -> None:
        try:
            changed = refresh_catalog()
        except Exception:
            changed = False
        self._catalog_refreshed = bool(changed)
        if changed:
            self.call_from_thread(self._update_header)

    def _gradient_color(self, index: int, span: int) -> str:
        span = max(1, span)
        wave = 0.5 + 0.5 * math.sin(
            2 * math.pi * (index / span - self._gradient_phase)
        )
        return _blend_hex(GRADIENT_FROM, GRADIENT_TO, wave)

    def _gradient_text(self, word: str, bold: bool = False) -> Text:
        text = Text()
        span = max(1, len(word) - 1)
        for index, char in enumerate(word):
            color = self._gradient_color(index, span)
            text.append(char, style=f"bold {color}" if bold else color)
        return text

    def _gradient_art(self) -> Text:
        text = Text()
        span = max(1, len(ART_LINES[0]) - 1)
        for row_index, line in enumerate(ART_LINES):
            if row_index:
                text.append("\n")
            for column, char in enumerate(line):
                if char == " ":
                    text.append(char)
                else:
                    text.append(char, style=self._gradient_color(column, span))
        return text

    def _brand(self) -> Text:
        line = Text()
        line.append("▌ ", style=ACCENT)
        line.append_text(self._gradient_text("markizagent", bold=True))
        line.append(f"   {VERSION}", style=FAINT)
        return line

    def _refresh_gradient(self) -> None:
        try:
            self.query_one("#brand", Static).update(self._brand(), layout=False)
        except Exception:
            pass
        if self._splash_art is not None:
            try:
                self._splash_art.update(self._gradient_art(), layout=False)
            except Exception:
                pass
        if self._splash_name is not None:
            try:
                width = len(ART_LINES[0]) if self.size.width >= 76 else 0
                self._splash_name.update(self._splash_name_text(width), layout=False)
            except Exception:
                pass

    def _splash_name_text(self, art_width: int) -> Text:
        pad = max(0, (art_width - len("markizagent")) // 2) if art_width else 0
        text = Text(" " * pad)
        text.append_text(self._gradient_text("markizagent", bold=True))
        return text

    def _context_status(self) -> dict[str, Any]:
        try:
            status = self.agent.context_info()
            self.current.context = status
            return status
        except Exception:
            return self.current.context or {}

    def _context_text(self, status: dict[str, Any] | None = None) -> Text:
        status = status if status is not None else self._context_status()
        text = Text()
        limit = int(status.get("limit") or 0)
        used = int(status.get("used") or 0)
        if not limit:
            return text
        percent = float(status.get("percent") or 0.0)
        color = ERR if percent >= 90 else (ACCENT if percent >= 70 else FAINT)
        text.append("ctx ", style=FAINT)
        text.append(format_tokens(used), style=color)
        text.append("/", style=FAINT)
        text.append(format_tokens(limit), style=FAINT)
        return text

    def _update_header(self) -> None:
        self.query_one("#brand", Static).update(self._brand())
        self._update_state()

        path = Text(self._short_path(str(self.config.workspace), 56), style=MUTED)
        self.query_one("#path", Static).update(path)

        meta = Text()
        meta.append(self._short_path(self.config.model, 30), style=MUTED)
        meta.append("   ", style="")
        meta.append(self._endpoint_label(), style=FAINT)
        self.query_one("#meta", Static).update(meta)

    def _update_state(self) -> None:
        state = Text()
        if self._busy and self._busy_since is not None:
            frame = SPINNER_FRAMES[self._spin_index % len(SPINNER_FRAMES)]
            elapsed = max(0.0, time.perf_counter() - self._busy_since)
            state.append(f"{frame} ", style=ACCENT)
            state.append("working", style=ACCENT)
            state.append(f"   {elapsed:.1f}s", style=FAINT)
        else:
            status = self._context_status()
            state.append("ready", style=FAINT)
            if status:
                state.append("   ", style="")
                state.append_text(self._context_text(status))
        self.query_one("#state", Static).update(state)

    def _tick(self) -> None:
        self._gradient_phase = (self._gradient_phase + 0.045) % 1.0
        self._refresh_gradient()
        if not self._busy:
            return
        self._spin_index = (self._spin_index + 1) % len(SPINNER_FRAMES)
        self._update_state()
        if self._thinking is not None:
            self._thinking.update(self._thinking_text())

    def _update_hint(self) -> None:
        hint = Text()
        if self._busy:
            hint.append("esc", style=f"bold {ACCENT}")
            hint.append(" stop", style=MUTED)
            hint.append("     ", style="")
            hint.append("ctrl+o", style=f"bold {ACCENT}")
            hint.append(" attach", style=MUTED)
        else:
            hint.append("enter", style=f"bold {ACCENT}")
            hint.append(" send", style=MUTED)
            hint.append("     ", style="")
            hint.append("f2", style=f"bold {ACCENT}")
            hint.append(" models", style=MUTED)
            hint.append("     ", style="")
            hint.append("f4", style=f"bold {ACCENT}")
            hint.append(" voice", style=MUTED)
            hint.append("     ", style="")
            hint.append("ctrl+n", style=f"bold {ACCENT}")
            hint.append(" tab", style=MUTED)
            hint.append("     ", style="")
            hint.append("ctrl+o", style=f"bold {ACCENT}")
            hint.append(" attach", style=MUTED)
            if self.attachments:
                hint.append("     ", style="")
                hint.append("esc", style=f"bold {ACCENT}")
                hint.append(" clear", style=MUTED)
        hint.append("     ", style="")
        hint.append("/help", style=f"bold {ACCENT}")
        hint.append(" commands", style=MUTED)
        self.query_one("#hint", Static).update(hint)

        approvals = Text()
        if self.tools.yolo:
            approvals.append("confirm off", style=ACCENT)
        else:
            approvals.append("confirm on", style=MUTED)
        self.query_one("#approvals", Static).update(approvals)

        try:
            stop = self.query_one("#stop-btn", Static)
            stop.styles.display = "block" if self._busy else "none"
        except Exception:
            pass

    def _model_label(self, limit: int = 40) -> str:
        model = self.config.model or "model"
        return model if len(model) <= limit else model[: limit - 1] + "…"

    @staticmethod
    def _short_path(path: str, limit: int = 26) -> str:
        return path if len(path) <= limit else "…" + path[-(limit - 1):]

    def _endpoint_label(self) -> str:
        base = self.config.base_url
        if not base:
            return "api.openai.com"
        return base.split("://", 1)[-1].rstrip("/")

    # -- attachments --------------------------------------------------------
    def _attach_start_dir(self) -> Path:
        prefs = load_prefs()
        last = prefs.get("attach_last_dir")
        if isinstance(last, str) and last.strip():
            path = Path(last).expanduser()
            try:
                if path.is_dir():
                    return path
            except OSError:
                pass
        try:
            if self.config.workspace.is_dir():
                return self.config.workspace
        except OSError:
            pass
        return Path.home()

    def _remember_attach_dir(self, value: str) -> None:
        try:
            path = clean_path(value).resolve()
            folder = path if path.is_dir() else path.parent
        except OSError:
            return
        prefs = load_prefs()
        prefs["attach_last_dir"] = str(folder)
        save_prefs(prefs)

    def _attachment_result(self, paths: list[Path] | None) -> None:
        if paths:
            self._remember_attach_dir(str(paths[0]))
            self._attach_paths([str(path) for path in paths])
        self.query_one("#prompt", PromptInput).focus()

    def _attach_paths(self, values: list[str]) -> None:
        added = 0
        errors: list[str] = []
        for value in values:
            path = clean_path(value)
            try:
                if not path.exists():
                    errors.append(f"not found: {value}")
                    continue
                if path.is_dir():
                    errors.append(f"is a directory: {value}")
                    continue
                attachment = Attachment.from_path(path)
            except OSError as exc:
                errors.append(f"{path.name or value}: {exc}")
                continue
            if any(existing.path == attachment.path for existing in self.attachments):
                continue
            self.attachments.append(attachment)
            added += 1

        if added:
            self._update_attachment_bar()
            self._update_hint()
        for error in errors:
            self.run_worker(self._add_notice(error, ERR))

    def _clear_attachments(self, notify: bool = False) -> None:
        if not self.attachments:
            return
        self.attachments = []
        self._update_attachment_bar()
        self._update_hint()
        if notify:
            self.run_worker(self._add_notice("attachments cleared", FAINT))

    def _update_attachment_bar(self) -> None:
        bar = self.query_one("#attachment-bar", Static)
        rows = group_counts(self.attachments)
        if not rows:
            bar.update("")
            bar.styles.display = "none"
            return

        text = Text()
        for index, (label, count, _kind) in enumerate(rows):
            if index:
                text.append("\n")
            text.append("Pasted ", style=MUTED)
            text.append(str(count), style=f"bold {ACCENT}")
            text.append(f" {label}", style=FG)
        bar.styles.display = "block"
        bar.update(text)
        self._scroll_chat()

    def _paths_from_text(self, text: str) -> list[str]:
        parts = [line.strip() for line in text.splitlines() if line.strip()]
        if not parts or len(parts) > 16:
            return []
        for part in parts:
            candidate = clean_path(part.strip("`"))
            try:
                if not candidate.is_file():
                    return []
            except OSError:
                return []
        return parts

    def _extract_dropped_paths(self, text: str) -> tuple[list[str], str]:
        """Pull absolute paths out of a prompt, leaving the typed message."""
        found: list[str] = []

        def quoted(match: re.Match[str]) -> str:
            raw = match.group(1) or match.group(2) or ""
            try:
                if clean_path(raw).is_file():
                    found.append(raw)
                    return " "
            except OSError:
                pass
            return match.group(0)

        cleaned = re.sub(r'"([^"]+)"|\'([^\']+)\'', quoted, text)

        def absolute(match: re.Match[str]) -> str:
            raw = match.group(0)
            try:
                if clean_path(raw).is_file():
                    found.append(raw)
                    return " "
            except OSError:
                pass
            return raw

        cleaned = re.sub(r"file://[^\s\"']+|[A-Za-z]:\\[^\s\"']+", absolute, cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        return found, cleaned

    def _mention_context(self, text: str) -> tuple[str, list[str]]:
        """Expand @path mentions into bounded file context for the model."""
        blocks: list[str] = []
        found: list[str] = []
        budget = 120_000
        seen: set[Path] = set()
        for match in re.finditer(r"(?<![\w@])@([^\s@]+)", text):
            raw = match.group(1).rstrip(".,;:!?)]}")
            if not raw:
                continue
            candidate = clean_path(raw)
            if not candidate.is_absolute():
                candidate = self.config.workspace / candidate
            try:
                target = candidate.resolve()
                workspace = self.config.workspace.resolve()
                if not (target == workspace or target.is_relative_to(workspace)):
                    continue
                if target in seen:
                    continue
                seen.add(target)
                if target.is_dir():
                    entries = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
                    listing = "\n".join(
                        f"{entry.name}{'/' if entry.is_dir() else ''}"
                        for entry in entries[:200]
                    )
                    rel = target.relative_to(workspace).as_posix() or "."
                    blocks.append(f"Directory `{rel}`:\n{listing}")
                    found.append(rel + "/")
                    continue
                if not target.is_file():
                    continue
                data = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if len(data) > 60_000:
                data = data[:60_000] + "\n… [file truncated]"
            if len(data) > budget:
                break
            rel = target.relative_to(self.config.workspace.resolve()).as_posix()
            blocks.append(f"File `{rel}`:\n```\n{data}\n```")
            found.append(rel)
            budget -= len(data)
            if budget <= 0:
                break
        if not blocks:
            return "", []
        return (
            "The user referenced these files with @ mentions:\n\n" + "\n\n".join(blocks),
            found,
        )

    async def _warn_image_attachments(self, attachments: list[Attachment]) -> None:
        if not attachments:
            return
        vision = self.agent.vision_enabled()
        for attachment in attachments:
            if attachment.kind != "image":
                continue
            if not vision:
                await self._add_notice(
                    f"{attachment.name}: this model does not accept images — attached as a path",
                    ACCENT,
                )
            elif attachment.size > MAX_IMAGE_BYTES:
                await self._add_notice(
                    f"{attachment.name} is {attachment.human_size} — too large to send inline",
                    ERR,
                )
            elif attachment.path.suffix.lower() in {".heic", ".heif", ".tif", ".tiff", ".avif"}:
                await self._add_notice(
                    f"{attachment.name}: {attachment.path.suffix} may not be supported by the model",
                    ACCENT,
                )

    def attach_pasted_paths(self, text: str) -> bool:
        """Attach files dropped or pasted into the prompt. Returns True if handled."""
        paths = self._paths_from_text(text)
        if not paths:
            return False
        self._attach_paths(paths)
        return True

    def action_attach_files(self) -> None:
        if os.name != "nt":
            self.action_attach_files_browser()
            return
        if self._native_open:
            return
        self._native_open = True
        self._pick_native(str(self._attach_start_dir()))

    def action_attach_files_browser(self) -> None:
        self.push_screen(AttachScreen(self._attach_start_dir()), self._attachment_result)

    @work(thread=True, exclusive=True)
    def _pick_native(self, initial_dir: str) -> None:
        try:
            paths = pick_files_native(initial_dir)
        except Exception as exc:
            self.app.call_from_thread(
                self._native_failed, f"{type(exc).__name__}: {exc}"
            )
            return
        self.app.call_from_thread(self._native_picked, paths)

    def _native_picked(self, paths: list[str]) -> None:
        self._native_open = False
        if not paths:
            return
        self._remember_attach_dir(paths[0])
        self._attach_paths(paths)
        try:
            self.query_one("#prompt", PromptInput).focus()
        except Exception:
            pass

    def _native_failed(self, error: str) -> None:
        self._native_open = False
        self.run_worker(
            self._add_notice(f"native picker failed: {error} — using browser", FAINT)
        )
        self.action_attach_files_browser()

    def action_clear_attachments(self) -> None:
        self._clear_attachments()

    def action_escape_action(self) -> None:
        if self._busy:
            self.action_stop()
        else:
            self._clear_attachments()

    def action_stop(self) -> None:
        """Abort the model stream, if one is running."""
        if not self._busy:
            return
        worker, self._agent_worker = self._agent_worker, None
        if worker is not None:
            worker.cancel()
        self._busy = False
        self._busy_since = None
        if self._render_timer is not None:
            self._render_timer.stop()
            self._render_timer = None
        self._md = None
        self._answer_role = None
        self._update_header()
        self._update_hint()
        self.run_worker(self._stop_thinking())
        self.run_worker(self._add_notice("stopped", FAINT))

    @on(Tabs.TabActivated, "#session-tabs")
    async def _tab_activated(self, event: Tabs.TabActivated) -> None:
        tab = event.tab
        if tab is None or tab.id is None:
            return
        if self._suppress_tab_activation:
            try:
                self.query_one("#session-tabs", Tabs).active = self.current.tab_id
            except Exception:
                pass
            return
        if tab.id == "new-tab-tab":
            try:
                self.query_one("#session-tabs", Tabs).active = self.current.tab_id
            except Exception:
                pass
            if not self._busy:
                self.action_new_session()
            return
        target = next((s for s in self.sessions if s.tab_id == tab.id), None)
        if target is None or target is self.current:
            return
        if self._busy:
            try:
                self.query_one("#session-tabs", Tabs).active = self.current.tab_id
            except Exception:
                pass
            await self._add_notice("stop the current reply before switching tabs", ACCENT)
            return
        await self._activate_session(target)

    def action_next_session(self) -> None:
        if self._busy or len(self.sessions) < 2:
            return
        index = self.sessions.index(self.current)
        self.run_worker(self._activate_session(self.sessions[(index + 1) % len(self.sessions)]))

    def action_prev_session(self) -> None:
        if self._busy or len(self.sessions) < 2:
            return
        index = self.sessions.index(self.current)
        self.run_worker(self._activate_session(self.sessions[(index - 1) % len(self.sessions)]))

    def action_close_session(self) -> None:
        self.run_worker(self._close_current_session())

    @on(events.Click, "#attach-btn")
    def _click_attach(self, event: events.Click) -> None:
        event.stop()
        self.action_attach_files()

    @on(events.Click, "#stop-btn")
    def _click_stop(self, event: events.Click) -> None:
        event.stop()
        self.action_stop()

    # -- chat rendering -----------------------------------------------------
    async def _role(self, label: str, kind: str = "bot") -> Static:
        chat = self._chat()
        line = Text()
        line.append(label, style=f"bold {MUTED}")
        line.append(f"   {time.strftime('%H:%M')}", style=FAINT)
        widget = Static(line, classes=f"role {kind}")
        await chat.mount(widget)
        self._scroll_chat()
        return widget

    async def _render_welcome(self) -> None:
        chat = self._chat()
        children: list[Static] = []

        if self.size.width >= 76:
            self._splash_art = Static(self._gradient_art(), classes="splash-art")
            children.append(self._splash_art)
        art_width = len(ART_LINES[0]) if self.size.width >= 76 else 0

        def centered(line: str) -> str:
            if not art_width:
                return line
            return " " * max(0, (art_width - len(line)) // 2) + line

        self._splash_name = Static(
            self._splash_name_text(art_width), classes="splash-name"
        )
        children.append(self._splash_name)
        children.append(
            Static(
                Text(
                    centered(f"terminal coding agent   ·   {VERSION}"),
                    style=FAINT,
                ),
                classes="splash-tagline",
            )
        )

        info = Text()
        rows = [
            ("workspace", self._short_path(str(self.config.workspace), 48)),
            ("model", self._short_path(self.config.model, 44)),
            ("endpoint", self._short_path(self._endpoint_label(), 48)),
        ]
        for label, value in rows:
            info.append(f"{label:<10}", style=FAINT)
            info.append(value, style=MUTED)
            info.append("\n")
        children.append(Static(info, classes="splash-info"))

        self._splash = Vertical(*children, classes="splash-wrap")
        await chat.mount(self._splash)

        if not self.config.has_credentials:
            warning = Text()
            warning.append("No model provider selected yet.\n", style=f"bold {ACCENT}")
            warning.append("Press ", style=MUTED)
            warning.append("f2", style=ACCENT)
            warning.append(
                " to pick a model. Providers and keys already configured in "
                "OpenCode are reused automatically.",
                style=MUTED,
            )
            await chat.mount(Static(warning, classes="notice"))
        self._scroll_chat()

    def _scroll_chat(self) -> None:
        try:
            self._chat().scroll_end(animate=False)
        except Exception:
            pass

    async def _add_user_message(self, text: str, attachments: list[Attachment] | None = None) -> None:
        if self._splash is not None:
            try:
                await self._splash.remove()
            except Exception:
                pass
            self._splash = None
            self._splash_art = None
            self._splash_name = None
        await self._role("you", "user")
        chat = self._chat()
        if text.strip():
            await chat.mount(Markdown(text, classes="msg user"))
        if attachments:
            line = Text()
            line.append("  ")
            line.append("attached  ", style=MUTED)
            names = ", ".join(attachment.name for attachment in attachments[:5])
            line.append(names, style=FG)
            if len(attachments) > 5:
                line.append(f"  +{len(attachments) - 5} more", style=FAINT)
            await chat.mount(Static(line, classes="notice attach-note"))
        self._scroll_chat()

    async def _add_notice(self, text: str, style: str = MUTED) -> None:
        chat = self._chat()
        line = Text()
        line.append("  ")
        line.append(text, style=style)
        await chat.mount(Static(line, classes="notice"))
        self._scroll_chat()

    async def _add_tool_line(self, name: str, args: dict[str, Any]) -> Static:
        verb = TOOL_VERBS.get(name, name)
        mark = TOOL_MARKS.get(name, "·")
        detail = tool_detail(name, args)

        line = Text()
        line.append(f"  {mark} ", style=ACCENT if mark in "+~-$" else FAINT)
        line.append(f"{verb}  ", style=MUTED)
        line.append(detail, style=FG)

        chat = self._chat()
        widget = Static(line, classes="tool")
        self._current_tool_line = line
        await chat.mount(widget)
        self._scroll_chat()
        return widget

    # -- loading state ------------------------------------------------------
    def _thinking_text(self) -> Text:
        frame = SPINNER_FRAMES[self._spin_index % len(SPINNER_FRAMES)]
        line = Text()
        line.append("  ")
        line.append(frame, style=ACCENT)
        line.append("  thinking", style=MUTED)
        return line

    def _schedule_thinking(self) -> None:
        if self._thinking_until is not None:
            self._thinking_until.stop()
        self._thinking_until = self.set_timer(0.45, self._begin_thinking)

    def _begin_thinking(self) -> None:
        self._thinking_until = None
        if not self._busy or self._md is not None or self._thinking is not None:
            return
        self.run_worker(self._mount_thinking())

    async def _mount_thinking(self) -> None:
        if not self._busy or self._md is not None or self._thinking is not None:
            return
        chat = self._chat()
        widget = Static(self._thinking_text(), classes="thinking")
        self._thinking = widget
        await chat.mount(widget)
        if not self._busy or self._md is not None:
            self._thinking = None
            try:
                await widget.remove()
            except Exception:
                pass
            return
        self._scroll_chat()

    async def _stop_thinking(self) -> None:
        if self._thinking_until is not None:
            self._thinking_until.stop()
            self._thinking_until = None
        widget = self._thinking
        self._thinking = None
        if widget is not None:
            try:
                await widget.remove()
            except Exception:
                pass

    # -- AgentUI protocol ---------------------------------------------------
    async def assistant_start(self) -> None:
        await self._stop_thinking()
        self._answer_started = time.perf_counter()
        self._answer_meta = None
        self._answer_role = await self._role(self._model_label(), "bot")
        chat = self._chat()
        self._stream_text = ""
        self._md = Markdown("", classes="msg bot")
        await chat.mount(self._md)
        self._scroll_chat()

    async def assistant_meta(self, meta: dict[str, Any]) -> None:
        self._answer_meta = dict(meta)

    async def assistant_delta(self, text: str) -> None:
        self._stream_text += text
        if self._render_timer is None:
            self._render_timer = self.set_timer(0.05, self._flush_stream)

    def _flush_stream(self) -> None:
        self._render_timer = None
        if self._md is not None:
            self._md.update(self._stream_text)
            self._scroll_chat()

    def _stats_tooltip(self, meta: dict[str, Any]) -> tuple[Text, dict[str, Any]] | None:
        if not self._stream_text.strip():
            return None

        duration = meta.get("duration")
        if not isinstance(duration, (int, float)) or duration <= 0:
            duration = max(0.0, time.perf_counter() - self._answer_started)
        duration = float(duration)

        ttft = meta.get("ttft")
        if not isinstance(ttft, (int, float)):
            ttft = 0.0

        tokens = meta.get("tokens")
        estimated = not isinstance(tokens, int) or tokens <= 0
        if estimated:
            tokens = max(1, round(len(self._stream_text.strip()) / 4))

        generation_time = duration - float(ttft)
        if generation_time <= 0.05:
            generation_time = max(duration, 0.001)
        rate = float(tokens) / generation_time if tokens else 0.0
        model = str(meta.get("model") or self.config.model or "model")

        tooltip = Text()
        tooltip.append(model, style=f"bold {FG}")
        tooltip.append("\n")
        bits = [f"{duration:.1f}s"]
        if rate:
            marker = "~" if estimated else ""
            bits.append(f"{marker}{rate:.0f} tok/s")
        if tokens:
            marker = "~" if estimated else ""
            bits.append(f"{marker}{tokens} tokens")
        tooltip.append("  ·  ".join(bits), style=MUTED)

        context = meta.get("context")
        if isinstance(context, dict) and context.get("limit"):
            self.current.context = context
            tooltip.append("\n")
            tooltip.append(
                f"context {format_tokens(int(context.get('used') or 0))}"
                f" / {format_tokens(int(context.get('limit') or 0))}",
                style=FAINT,
            )
            turn_cost = meta.get("cost")
            if isinstance(turn_cost, (int, float)) and turn_cost > 0:
                tooltip.append(f"   ·   ${float(turn_cost):.5f}", style=FAINT)

        stats = {
            "model": model,
            "duration": duration,
            "ttft": float(ttft),
            "tokens": tokens,
            "rate": rate,
            "estimated": estimated,
            "prompt_tokens": meta.get("prompt_tokens"),
            "completion_tokens": meta.get("completion_tokens"),
            "cost": meta.get("cost"),
            "context": context,
        }
        return tooltip, stats

    async def assistant_end(self) -> None:
        if self._render_timer is not None:
            self._render_timer.stop()
            self._render_timer = None
        if self._md is not None:
            await self._md.update(self._stream_text)
            result = self._stats_tooltip(self._answer_meta or {})
            if result is not None:
                tooltip, stats = result
                self._last_stats = stats
                self._md.tooltip = tooltip
                for child in self._md.query("*"):
                    child.tooltip = tooltip
                if self._answer_role is not None:
                    self._answer_role.tooltip = tooltip
        self._md = None
        self._answer_role = None
        self._scroll_chat()

    async def tool_start(self, name: str, args: dict[str, Any]) -> None:
        await self._stop_thinking()
        self._current_tool_widget = await self._add_tool_line(name, args)

    async def tool_end(self, name: str, ok: bool, text: str) -> None:
        widget = self._current_tool_widget
        if widget is not None:
            line = self._current_tool_line.copy() if self._current_tool_line else Text()
            line.append("\n    ")
            line.append("ok" if ok else "failed", style=OK if ok else ERR)
            summary = first_line(text)
            if summary:
                line.append("  ·  ", style=FAINT)
                line.append(summary, style=MUTED)
            widget.update(line)
        self._scroll_chat()

    async def agent_notice(self, text: str, style: str = "") -> None:
        colors = {
            "error": ERR,
            "err": ERR,
            "accent": ACCENT,
            "muted": MUTED,
            "faint": FAINT,
            "ok": OK,
        }
        await self._add_notice(text, colors.get(style, style or MUTED))

    async def context_changed(self, status: dict[str, Any]) -> None:
        self.current.context = status
        self.current.agent.last_compaction = self.current.agent.last_compaction
        self._update_header()

    # -- confirmations ------------------------------------------------------
    async def _confirm(self, title: str, detail: str) -> bool:
        if len(detail) > 600:
            detail = detail[:600] + "…"
        action = "Run" if title.lower().startswith("run") else "Delete"
        return bool(await self.push_screen_wait(ConfirmScreen(title, detail, action)))

    # -- prompt handling ----------------------------------------------------
    @on(Input.Submitted, "#prompt")
    async def _submit(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        prompt = self.query_one("#prompt", PromptInput)
        prompt.value = ""

        if text:
            prompt.remember(text)

        if self._busy:
            await self._add_notice("still working on the previous request", ACCENT)
            return

        if text.startswith("/"):
            await self._handle_command(text)
            return

        mentioned = ""
        if text:
            self.current.last_user_text = text
            self._set_session_title(self.current, text)
            mentioned, mentioned_paths = self._mention_context(text)
            if mentioned_paths:
                await self._add_notice(
                    f"context added  ·  {len(mentioned_paths)} file"
                    f"{'s' if len(mentioned_paths) != 1 else ''}",
                    FAINT,
                )

        if text:
            dropped, cleaned = self._extract_dropped_paths(text)
            if dropped:
                self._attach_paths(dropped)
                text = cleaned
                if not text:
                    return
            paths = self._paths_from_text(text)
            if paths:
                self._attach_paths(paths)
                return

        if not text and not self.attachments:
            return

        attachments = list(self.attachments)
        self.attachments = []
        self._update_attachment_bar()
        self._update_hint()

        await self._add_user_message(text, attachments)
        await self._warn_image_attachments(attachments)
        self._busy = True
        self._busy_since = time.perf_counter()
        self._turns += 1
        self._update_header()
        self._update_hint()
        self._schedule_thinking()
        send_text = f"{text}\n\n{mentioned}".strip() if mentioned else text
        self._agent_worker = self._run_agent(send_text, attachments)

    @work(exclusive=True)
    async def _run_agent(self, text: str, attachments: list[Attachment]) -> None:
        started = time.perf_counter()
        session = self.current
        user_text = session.last_user_text
        try:
            await self.agent.send(text, attachments)
            if user_text:
                self._generate_ai_title(session, user_text)
        except Exception as exc:  # last-resort guard
            await self._add_notice(f"{type(exc).__name__}: {exc}", ERR)
        finally:
            await self._stop_thinking()
            self._last_elapsed = time.perf_counter() - started
            self._busy = False
            self._busy_since = None
            self._update_header()
            self._update_hint()
            self._scroll_chat()

    @work(exclusive=True)
    async def _run_compact(self) -> None:
        try:
            await self.agent.compact()
        except Exception as exc:
            await self._add_notice(f"{type(exc).__name__}: {exc}", ERR)
        finally:
            self._busy = False
            self._busy_since = None
            self._update_header()
            self._update_hint()
            self._scroll_chat()

    @work(exclusive=True)
    async def _reload_mcp(self) -> None:
        try:
            await self.mcp.reload()
            count = len(self.mcp.schemas())
            if count:
                await self._add_notice(
                    f"MCP ready  ·  {count} tool{'s' if count != 1 else ''}", MUTED
                )
            else:
                await self._add_notice("MCP: no tools available", FAINT)
        except Exception as exc:
            await self._add_notice(f"MCP reload failed: {type(exc).__name__}: {exc}", ERR)
        finally:
            self._mcp_started = True
            self._busy = False
            self._busy_since = None
            self._update_header()
            self._update_hint()

    async def _handle_command(self, raw: str) -> None:
        parts = raw.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in {"/quit", "/exit", "/q"}:
            self.exit()
        elif cmd in {"/help", "/?", "/h"}:
            self.push_screen(HelpScreen())
        elif cmd == "/clear":
            self.action_clear_screen()
        elif cmd in {"/new", "/tab"}:
            self.action_new_session()
        elif cmd == "/close":
            self.action_close_session()
        elif cmd == "/attach":
            if arg:
                self._attach_paths([arg])
            else:
                self.action_attach_files()
        elif cmd == "/unattach":
            self._clear_attachments(notify=True)
        elif cmd in {"/model", "/models"}:
            if arg:
                self._model_chosen(
                    Choice(model=arg, label=arg, provider="manual", source="manual")
                )
            else:
                self.action_pick_model()
        elif cmd == "/voice":
            self.action_voice_input()
        elif cmd == "/tools":
            names = ", ".join(schema["function"]["name"] for schema in self.tools.schemas())
            await self._add_notice(names)
        elif cmd in {"/context", "/ctx"}:
            info = self.agent.context_info()
            used = format_tokens(int(info["used"]))
            limit = format_tokens(int(info["limit"]))
            source = info["source"]
            usage = info.get("last_usage") or {}
            cost = float(info.get("total_cost") or 0.0)
            lines = [
                f"context  {used} / {limit}   ({info['percent']:.1f}%)",
                f"window   {source}   compact at {self.config.compact_at:.0%}",
                f"last     prompt {usage.get('prompt_tokens', '—')}   "
                f"completion {usage.get('completion_tokens', '—')}   "
                f"cached {usage.get('cached_tokens', '—')}",
                f"session  prompt {info['total_prompt_tokens']}   "
                f"completion {info['total_completion_tokens']}   "
                f"cost ${cost:.5f}",
                f"compactions  {info['compactions']}",
            ]
            await self._add_notice("\n".join(lines))
        elif cmd == "/compact":
            if self._busy:
                await self._add_notice("still working — stop first", ACCENT)
            else:
                self._busy = True
                self._busy_since = time.perf_counter()
                self._update_header()
                self._update_hint()
                self._agent_worker = self._run_compact()
        elif cmd == "/mcp":
            if arg.strip().lower() == "reload":
                if self._busy:
                    await self._add_notice("stop the current reply first", ACCENT)
                else:
                    self._busy = True
                    self._busy_since = time.perf_counter()
                    self._update_header()
                    self._agent_worker = self._reload_mcp()
            else:
                statuses = self.mcp.statuses()
                if not statuses:
                    await self._add_notice(
                        "no MCP servers configured — see ~/.markizagent/mcp.json", FAINT
                    )
                else:
                    lines = []
                    for status in statuses:
                        error = f"  ·  {status.error}" if status.error else ""
                        lines.append(
                            f"{status.name}  [{status.transport}]  {status.state}  "
                            f"{status.tool_count} tool"
                            f"{'s' if status.tool_count != 1 else ''}{error}"
                        )
                    lines.append("reload with /mcp reload")
                    await self._add_notice("\n".join(lines))
        elif cmd in {"/init", "/memory"}:
            if cmd == "/init":
                target = self.config.workspace / "AGENTS.md"
                if target.exists():
                    await self._add_notice(f"already exists: {target}", MUTED)
                else:
                    target.write_text(
                        "# Project instructions for MarkizAgent\n\n"
                        "- Describe the project, stack and how to run tests.\n"
                        "- Add coding conventions, commands and gotchas.\n"
                        "- This file is loaded into the system prompt automatically.\n",
                        encoding="utf-8",
                    )
                    self.agent.reload_instructions()
                    await self._add_notice(f"created {target}", OK)
            else:
                files = load_instructions(self.config.workspace)
                if not files:
                    await self._add_notice(
                        "no AGENTS.md or MARKIZ.md files loaded — /init creates one", FAINT
                    )
                else:
                    lines = [f"{path}" for path, _text in files]
                    await self._add_notice("\n".join(lines))
        elif cmd == "/yolo":
            self.tools.yolo = not self.tools.yolo
            self._update_hint()
            state = "off — delete and shell run without asking" if self.tools.yolo else "on — delete and shell ask first"
            await self._add_notice(f"confirm {state}", ACCENT if self.tools.yolo else MUTED)
        elif cmd == "/about":
            info = (
                f"{APP_NAME} {VERSION}\n"
                f"workspace  {self.config.workspace}\n"
                f"model      {self.config.model}\n"
                f"endpoint   {self._endpoint_label()}\n"
                f"auth       {self.config.credential_source}\n"
                f"turns {self._turns}   tools {self.tools.calls}   last reply {self._last_elapsed:.1f}s"
            )
            await self._add_notice(info)
        else:
            await self._add_notice(f"unknown command {cmd} — try /help", ACCENT)

    # -- voice input --------------------------------------------------------
    def action_voice_input(self) -> None:
        if self._busy:
            self.run_worker(
                self._add_notice("still working — press esc to stop first", ACCENT)
            )
            return
        if self._voice_busy:
            if self._voice_stop is not None:
                self._voice_stop.set()
                self.run_worker(self._add_notice("finishing voice…", FAINT))
            return
        self._voice_busy = True
        self._voice_stop = threading.Event()
        self.run_worker(self._voice_worker())

    async def _voice_worker(self) -> None:
        language = voice.speech_language()
        termux = voice.is_termux()
        streaming = (not termux) and voice.supports_streaming(language)
        try:
            prompt = self.query_one("#prompt", PromptInput)
            value = prompt.value
            self._voice_prefix = value + (
                " " if value and not value.endswith(" ") else ""
            )
            self._voice_committed = ""

            if streaming and not voice.model_ready(language):
                await self._add_notice(
                    "downloading the speech model (one time, ~46 MB)…", MUTED
                )
                try:
                    await asyncio.to_thread(voice.ensure_model, language)
                except voice.VoiceError as exc:
                    await self._add_notice(f"{exc} Using Google instead.", MUTED)
                    streaming = False

            if streaming:
                await self._add_notice(
                    "listening… speak now (f4 to stop)", ACCENT
                )
                await asyncio.to_thread(
                    voice.stream_microphone,
                    language,
                    self._voice_partial_from_thread,
                    self._voice_final_from_thread,
                    self._voice_stop,
                )
            elif termux:
                await self._add_notice(
                    f"listening… speak now ({language} · Termux voice, f4 to stop)",
                    ACCENT,
                )
                audio = await asyncio.to_thread(
                    voice.record_termux, self._voice_stop
                )
                text = await asyncio.to_thread(
                    voice.transcribe_audio, audio, language
                )
                self._voice_commit(text)
            else:
                await self._add_notice(f"listening… speak now ({language})", ACCENT)
                audio = await asyncio.to_thread(
                    voice.record_microphone, None, None, self._voice_stop
                )
                text = await asyncio.to_thread(
                    voice.transcribe_audio, audio, language
                )
                self._voice_commit(text)
        except voice.VoiceError as exc:
            await self._add_notice(str(exc), ERR)
        except Exception as exc:  # noqa: BLE001 - keep the TUI alive
            await self._add_notice(f"voice input failed: {exc}", ERR)
        finally:
            self._voice_busy = False
            self._voice_stop = None
            self._voice_show("")
            try:
                self.query_one("#prompt", PromptInput).focus()
            except Exception:
                pass

    def _voice_partial_from_thread(self, text: str) -> None:
        try:
            self.call_from_thread(self._voice_show, text)
        except Exception:
            pass

    def _voice_final_from_thread(self, text: str) -> None:
        try:
            self.call_from_thread(self._voice_commit, text)
        except Exception:
            pass

    def _voice_show(self, partial: str) -> None:
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except Exception:
            return
        prompt.value = f"{self._voice_prefix}{self._voice_committed}{partial}"
        prompt.cursor_position = len(prompt.value)

    def _voice_commit(self, text: str) -> None:
        cleaned = " ".join(str(text or "").split()).strip()
        if cleaned:
            if self._voice_committed and not self._voice_committed.endswith(" "):
                self._voice_committed += " "
            self._voice_committed += cleaned
            if not self._voice_committed.endswith(" "):
                self._voice_committed += " "
        self._voice_show("")

    # -- model switching ----------------------------------------------------
    def action_pick_model(self) -> None:
        self.push_screen(ModelPickerScreen(self.config), self._model_chosen)

    def _model_chosen(self, choice: Choice | None) -> None:
        if choice is None:
            return
        previous_base = self.config.base_url
        base = choice.base_url if choice.base_url is not None else previous_base

        key = str(choice.api_key or "").strip()
        if not key and base and previous_base and base.rstrip("/").lower() == previous_base.rstrip("/").lower():
            key = self.config.api_key
        if not key and base:
            account = account_for_base(base)
            if account:
                key = str(account.get("api_key") or "").strip()
        if not key and base:
            env_base = (os.environ.get("MARKIZ_BASE_URL") or "").rstrip("/").lower()
            env_key = (
                os.environ.get("MARKIZ_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or ""
            ).strip()
            if env_key and env_base and base.rstrip("/").lower() == env_base:
                key = env_key
        if not key and choice.provider_id:
            credentials = provider_credentials(choice.provider_id) or {}
            key = str(credentials.get("api_key") or "").strip()

        if not key and choice.source == "builtin":
            preset = PRESET_BY_ID.get(choice.provider_id or "")
            if preset is not None and preset.needs_key:
                self.run_worker(
                    self._add_notice(
                        f"{choice.provider} has no key — pick an OpenCode model with f2, "
                        "or add a custom key with f3 if needed",
                        FAINT,
                    )
                )
                return

        self.agent.reconfigure(choice.model, base, key)
        if choice.source == "free":
            self.config.credential_source = "opencode-free"
            self.config.provider_id = choice.provider_id
        prefs = load_prefs()
        prefs.update(
            {
                "model": choice.model,
                "base_url": base,
                "provider": choice.provider,
                "model_source": "picker",
            }
        )
        if choice.source in {"opencode", "free"} and choice.provider_id:
            prefs["opencode_provider"] = choice.provider_id
        else:
            prefs.pop("opencode_provider", None)
        save_prefs(prefs)

        self._update_header()
        self.run_worker(self._add_notice(f"model  {choice.label}   {choice.provider}", MUTED))

    # -- providers / API keys (F3) -----------------------------------------
    def action_pick_providers(self) -> None:
        if self._busy:
            self.run_worker(
                self._add_notice("still working — press esc to stop first", ACCENT)
            )
            return
        self.push_screen(ProvidersScreen(self.config), self._provider_saved)

    def _provider_saved(self, result: dict[str, Any] | None) -> None:
        if not result:
            return
        name = str(result.get("name") or "provider")
        provider_id = str(result.get("id") or "")

        if result.get("remove"):
            if provider_id:
                remove_account(provider_id)
            self.run_worker(self._add_notice(f"key removed  {name}", FAINT))
            return

        base_url = str(result.get("base_url") or "").strip()
        model = str(result.get("model") or "").strip()
        key = str(result.get("api_key") or "").strip()
        if not (provider_id and base_url and model):
            return

        save_account(provider_id, name, base_url, key, model)
        self.agent.reconfigure(model, base_url, key)
        prefs = load_prefs()
        prefs.update(
            {
                "model": model,
                "base_url": base_url,
                "provider": name,
                "model_source": "picker",
            }
        )
        prefs.pop("opencode_provider", None)
        save_prefs(prefs)

        self._update_header()
        self.run_worker(
            self._add_notice(f"key saved  {name}   ·   {model}", MUTED)
        )

    # -- actions ------------------------------------------------------------
    def action_clear_screen(self) -> None:
        chat = self._chat()
        chat.remove_children()
        self._md = None
        self._splash = None
        self._splash_art = None
        self._splash_name = None
        self._scroll_chat()

    def action_new_session(self) -> None:
        if self._busy:
            self.run_worker(
                self._add_notice("stop the current reply before opening a new tab", ACCENT),
                exclusive=False,
            )
            return
        self.run_worker(self._new_session(), exclusive=False)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(
        prog="markizagent",
        description="MarkizAgent - a terminal coding agent.",
    )
    parser.add_argument("-w", "--workspace", help="Workspace directory (default: cwd)")
    parser.add_argument("-m", "--model", help="Model name (overrides MARKIZ_MODEL)")
    parser.add_argument("--base-url", help="OpenAI-compatible base URL")
    parser.add_argument("--yolo", action="store_true", help="Skip approval prompts (dangerous)")
    parser.add_argument("--serve", action="store_true", help="Serve the web GUI instead of the TUI")
    parser.add_argument("--host", default="127.0.0.1", help="Web GUI bind host (with --serve)")
    parser.add_argument("--port", type=int, default=8765, help="Web GUI port (with --serve)")
    parser.add_argument("-v", "--version", action="version", version=f"{APP_NAME} {VERSION}")
    args = parser.parse_args(argv)

    config = build_config(
        workspace=args.workspace,
        model=args.model,
        base_url=args.base_url,
        yolo=args.yolo,
    )
    if args.serve:
        from .server import serve

        serve(config, host=args.host, port=args.port)
        return
    MarkizApp(config).run()


if __name__ == "__main__":
    main()

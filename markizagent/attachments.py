"""Attachments: classify, read, and package files for the model."""

from __future__ import annotations

import base64
import mimetypes
from dataclasses import dataclass
from pathlib import Path

IMAGE_EXT = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".avif", ".ico",
}
VIDEO_EXT = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".wmv", ".flv", ".mpeg", ".mpg",
}
GIF_EXT = {".gif"}

TEXT_EXT = {
    ".txt", ".md", ".markdown", ".rst", ".org", ".tex",
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte", ".astro",
    ".json", ".jsonc", ".json5", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties",
    ".env", ".css", ".scss", ".sass", ".less", ".html", ".htm", ".xml", ".svg",
    ".sql", ".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat", ".cmd",
    ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".cs", ".java", ".kt", ".kts", ".scala",
    ".go", ".rs", ".rb", ".php", ".lua", ".r", ".swift", ".m", ".mm", ".dart", ".zig",
    ".nim", ".ex", ".exs", ".erl", ".hrl", ".hs", ".lhs", ".clj", ".cljs", ".edn",
    ".gradle", ".cmake", ".dockerfile", ".gitignore", ".gitattributes", ".editorconfig",
    ".csv", ".tsv", ".log", ".diff", ".patch",
}

KIND_LABELS = {
    "image": ("Image", "Images"),
    "video": ("Video", "Videos"),
    "gif": ("Gif", "Gifs"),
    "file": ("File", "Files"),
}

MAX_TEXT_BYTES = 512_000
MAX_TEXT_CHARS = 24_000
MAX_IMAGE_BYTES = 20 * 1024 * 1024


def human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def classify(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in GIF_EXT:
        return "gif"
    if suffix in IMAGE_EXT:
        return "image"
    if suffix in VIDEO_EXT:
        return "video"
    return "file"


def _looks_textual(path: Path) -> bool:
    if path.suffix.lower() in TEXT_EXT:
        return True
    if path.suffix:
        return False
    try:
        sample = path.read_bytes()[:4096]
    except OSError:
        return False
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


@dataclass(frozen=True)
class Attachment:
    path: Path
    kind: str
    size: int

    @classmethod
    def from_path(cls, path: Path) -> "Attachment":
        resolved = path.expanduser().resolve()
        return cls(path=resolved, kind=classify(resolved), size=resolved.stat().st_size)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def human_size(self) -> str:
        return human_size(self.size)

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, KIND_LABELS["file"])[0]

    @property
    def is_text(self) -> bool:
        return self.kind == "file" and _looks_textual(self.path)

    def image_data_url(self) -> str | None:
        if self.kind != "image" or self.size > MAX_IMAGE_BYTES:
            return None
        try:
            data = self.path.read_bytes()
        except OSError:
            return None
        mime = mimetypes.guess_type(self.path.name)[0] or "image/png"
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"

    def context_block(self) -> str:
        """What the model sees for this attachment."""
        header = f"[attached {self.kind}: {self.name} · {self.human_size} · {self.path}]"
        if not self.is_text:
            return header

        try:
            raw = self.path.read_bytes()[:MAX_TEXT_BYTES]
        except OSError as exc:
            return f"{header} (unreadable: {exc})"
        text = raw.decode("utf-8", errors="replace")
        truncated = len(text) > MAX_TEXT_CHARS
        body = text[:MAX_TEXT_CHARS]
        note = "\n… truncated" if truncated else ""
        return f"{header}\n{body}{note}\n[/attached {self.name}]"


def group_counts(attachments: list[Attachment]) -> list[tuple[str, int, str]]:
    """[(plural_label, count, kind)] in a stable order, only non-empty kinds."""
    order = ("image", "video", "file", "gif")
    counts: dict[str, int] = {}
    for attachment in attachments:
        counts[attachment.kind] = counts.get(attachment.kind, 0) + 1
    rows: list[tuple[str, int, str]] = []
    for kind in order:
        count = counts.get(kind, 0)
        if not count:
            continue
        singular, plural = KIND_LABELS[kind]
        rows.append((singular if count == 1 else plural, count, kind))
    return rows

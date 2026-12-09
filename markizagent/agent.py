"""The agent loop: streams model output, runs tools, feeds results back."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Protocol

try:
    from openai import AsyncOpenAI
except ImportError:  # Termux/minimal installs: stdlib fallback client
    from .httpclient import FallbackClient as AsyncOpenAI

from .attachments import Attachment
from .config import Config
from .context import (
    context_limit,
    cost_estimate,
    estimate_tokens,
    format_tokens,
    model_cost,
)
from .tools import Tools

VISION_PATTERN = re.compile(
    r"(gpt-4o|gpt-4\.1|gpt-5|gpt-4-turbo|o3|o4|claude|gemini|deepseek|"
    r"grok-.*vision|qwen.*(?:vl|vision)|llava|pixtral|"
    r"glm-4(?:\.\d+)?v|internvl|minicpm|molmo|omni|mistral-small)",
    re.IGNORECASE,
)


class AgentUI(Protocol):
    async def assistant_start(self) -> None: ...
    async def assistant_delta(self, text: str) -> None: ...
    async def assistant_meta(self, meta: dict[str, Any]) -> None: ...
    async def assistant_end(self) -> None: ...
    async def tool_start(self, name: str, args: dict[str, Any]) -> None: ...
    async def tool_end(self, name: str, ok: bool, text: str) -> None: ...
    async def agent_notice(self, text: str, style: str = "") -> None: ...
    async def context_changed(self, status: dict[str, Any]) -> None: ...

class Agent:
    def __init__(self, config: Config, tools: Tools, ui: AgentUI):
        self.config = config
        self.tools = tools
        self.ui = ui
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": config.system_prompt()}
        ]
        self.client = self._make_client()
        self.last_error: str | None = None
        self._usage_supported: bool | None = None
        self.last_usage: dict[str, int] = {}
        self.last_prompt_tokens: int | None = None
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cost = 0.0
        self.compactions = 0
        self.last_compaction: dict[str, Any] | None = None
        self._compacting = False

    def _make_client(self) -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key=self.config.api_key or "not-needed",
            base_url=self.config.base_url,
            timeout=180.0,
            max_retries=2,
        )

    # -- session ------------------------------------------------------------
    def reset(self) -> None:
        self.messages = [{"role": "system", "content": self.config.system_prompt()}]
        self.last_usage = {}
        self.last_prompt_tokens = None
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cost = 0.0
        self.compactions = 0
        self.last_compaction = None

    def reload_instructions(self) -> None:
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0]["content"] = self.config.system_prompt()

    def set_model(self, model: str) -> None:
        self.config.model = model
        self.last_prompt_tokens = None

    def reconfigure(self, model: str, base_url: str | None, api_key: str | None) -> None:
        """Switch model/endpoint without losing the conversation."""
        self.config.model = model
        self.config.base_url = base_url
        self.config.api_key = api_key or ""
        self.client = self._make_client()
        self._usage_supported = None
        self.last_prompt_tokens = None
        self.last_usage = {}
        self.reload_instructions()

    # -- context accounting -------------------------------------------------
    def context_info(self) -> dict[str, Any]:
        prefs = (
            {"context_window": self.config.context_window}
            if self.config.context_window
            else None
        )
        try:
            limit, source = context_limit(
                self.config.model,
                self.config.base_url,
                self.config.provider_id,
                prefs=prefs,
            )
        except Exception:
            limit, source = 128_000, "fallback"
        estimated = estimate_tokens(self.messages)
        used = max(estimated, self.last_prompt_tokens or 0)
        percent = (used / limit * 100.0) if limit else 0.0
        cost = model_cost(self.config.model, self.config.base_url)
        return {
            "model": self.config.model,
            "limit": limit,
            "source": source,
            "estimated": estimated,
            "used": used,
            "percent": percent,
            "remaining": max(0, limit - used),
            "last_prompt_tokens": self.last_prompt_tokens or 0,
            "last_usage": dict(self.last_usage),
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "total_cost": self.total_cost,
            "compactions": self.compactions,
            "cost": cost,
        }

    async def _notify_context(self) -> None:
        notify = getattr(self.ui, "context_changed", None)
        if notify is not None:
            try:
                await notify(self.context_info())
            except Exception:
                pass

    async def _notify_notice(self, text: str, style: str = "") -> None:
        notify = getattr(self.ui, "agent_notice", None)
        if notify is not None:
            try:
                await notify(text, style)
            except Exception:
                pass

    @property
    def turn_count(self) -> int:
        return sum(1 for m in self.messages if m.get("role") == "user")

    # -- attachments --------------------------------------------------------
    def vision_enabled(self) -> bool:
        """Whether images can be sent inline to the current model."""
        override = os.environ.get("MARKIZ_VISION", "").strip().lower()
        if override in {"1", "true", "yes", "on"}:
            return True
        if override in {"0", "false", "no", "off"}:
            return False
        return bool(VISION_PATTERN.search(self.config.model or ""))

    def _user_content(
        self, user_text: str, attachments: list[Attachment]
    ) -> str | list[dict[str, Any]]:
        if not attachments:
            return user_text

        blocks: list[str] = []
        images: list[dict[str, Any]] = []
        inline_images = self.vision_enabled()

        for attachment in attachments:
            if attachment.kind == "image" and inline_images:
                data_url = attachment.image_data_url()
                if data_url:
                    images.append({"type": "image_url", "image_url": {"url": data_url}})
                    blocks.append(f"[image attached inline: {attachment.name}]")
                    continue
            blocks.append(attachment.context_block())

        text = user_text.strip()
        if blocks:
            if text:
                text += "\n\n"
            text += "Attached context:\n\n" + "\n\n".join(blocks)

        if not images:
            return text
        return [{"type": "text", "text": text}, *images]

    # -- main loop ----------------------------------------------------------
    async def send(self, user_text: str, attachments: list[Attachment] | None = None) -> None:
        self.last_error = None
        content = self._user_content(user_text, attachments or [])
        self.messages.append({"role": "user", "content": content})

        for step in range(max(1, self.config.max_steps)):
            try:
                # Keep the newest user request verbatim; summarize older turns.
                await self._maybe_compact(keep_last_user=(step == 0))
                used_tools = await self._turn()
            except Exception as exc:
                self.last_error = _friendly_error(exc, self.config)
                await self.ui.assistant_start()
                await self.ui.assistant_delta(self.last_error)
                await self.ui.assistant_end()
                await self._notify_context()
                return
            if not used_tools:
                await self._notify_context()
                return

        note = (
            f"⚠ Reached the step limit ({self.config.max_steps}). "
            "Ask me to continue if the task isn't finished."
        )
        await self.ui.assistant_start()
        await self.ui.assistant_delta(note)
        await self.ui.assistant_end()
        await self._notify_context()

    # -- compaction ---------------------------------------------------------
    async def compact(self) -> dict[str, Any] | None:
        """Manually summarize the whole conversation into a detailed checkpoint."""
        if self._compacting:
            return None
        if len(self.messages) <= 1:
            await self._notify_notice("nothing to compact yet", "muted")
            return None
        return await self._compact(keep_last_user=False, manual=True)

    async def _maybe_compact(self, keep_last_user: bool) -> None:
        if self._compacting or len(self.messages) <= 2:
            return
        info = self.context_info()
        limit = int(info["limit"]) or 128_000
        used = int(info["used"])
        threshold = max(0.5, min(0.99, float(self.config.compact_at)))
        # Always reserve room for the model's next answer.
        reserve = min(max(4_000, int(limit * 0.08)), 32_000)
        if used < int(limit * threshold) and (limit - used) > reserve:
            return
        await self._compact(keep_last_user=keep_last_user, manual=False)

    async def _compact(self, keep_last_user: bool, manual: bool) -> dict[str, Any] | None:
        if self._compacting:
            return None
        self._compacting = True
        before = self.context_info()
        keep: dict[str, Any] | None = None
        body = self.messages[1:]
        if keep_last_user and body and body[-1].get("role") == "user":
            keep = body[-1]
            body = body[:-1]
        if not body:
            self._compacting = False
            return None

        await self._notify_notice(
            f"compacting context  ·  {format_tokens(int(before['used']))} "
            f"/ {format_tokens(int(before['limit']))}",
            "accent",
        )
        started = time.perf_counter()
        try:
            summary = await self._summarize_messages(body)
        except Exception as exc:
            summary = self._local_summary(body)
            await self._notify_notice(
                f"model summary failed ({type(exc).__name__}); used a local checkpoint",
                "error",
            )
        finally:
            self._compacting = False

        if not summary.strip():
            summary = self._local_summary(body)

        checkpoint = (
            "[Conversation checkpoint — created by MarkizAgent during context compaction]\n"
            "This is a detailed handoff summary of the earlier conversation. "
            "Treat it as authoritative context, not as a new user request.\n\n"
            f"{summary.strip()}"
        )
        system = self.messages[0] if self.messages else {
            "role": "system",
            "content": self.config.system_prompt(),
        }
        self.messages = [system, {"role": "user", "content": checkpoint}]
        if keep is not None:
            self.messages.append(keep)

        self.last_prompt_tokens = None
        self.compactions += 1
        duration = time.perf_counter() - started
        after = self.context_info()
        self.last_compaction = {
            "before": before,
            "after": after,
            "duration": duration,
            "manual": manual,
        }
        await self._notify_notice(
            f"context compacted  ·  {format_tokens(int(before['used']))} → "
            f"{format_tokens(int(after['estimated']))}  ·  {duration:.1f}s",
            "accent",
        )
        await self._notify_context()
        return self.last_compaction

    async def _summarize_messages(self, body: list[dict[str, Any]]) -> str:
        info = self.context_info()
        limit = int(info["limit"]) or 128_000
        budget = max(8_000, min(120_000, int(limit * 0.5)))
        chunks = _split_transcript(body, budget)
        summaries: list[str] = []
        for index, chunk in enumerate(chunks):
            label = (
                f"Part {index + 1} of {len(chunks)}.\n\n"
                if len(chunks) > 1
                else ""
            )
            summaries.append(await self._summarize_text(label + chunk))
        if len(summaries) == 1:
            return summaries[0]
        merged = "\n\n---\n\n".join(
            f"Summary of part {i + 1}:\n{text}"
            for i, text in enumerate(summaries)
        )
        return await self._summarize_text(
            "Below are summaries of consecutive parts of one long conversation. "
            "Merge them into one detailed handoff, deduplicating repeated facts.\n\n"
            + merged
        )

    async def _summarize_text(self, transcript: str) -> str:
        system = (
            "You are compacting a coding-agent conversation. Write a detailed handoff "
            "summary that another agent can continue from without the original transcript. "
            "Preserve, with exact names: user goals and constraints; decisions and why; "
            "every file created, modified, moved or deleted; important code snippets; "
            "commands and test results; errors and fixes; current state; open tasks; "
            "attachments and their contents; and any project instructions. "
            "Use short headed bullet sections. Do not invent facts and do not omit specifics."
        )
        response = await self.client.chat.completions.create(
            model=self.config.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": f"Conversation transcript:\n\n{transcript}"},
            ],
            temperature=0.1,
            max_tokens=max(1_500, min(12_000, int((self.context_info()["limit"] or 128_000) * 0.04))),
        )
        content = response.choices[0].message.content if response.choices else ""
        return str(content or "").strip()

    @staticmethod
    def _local_summary(body: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for message in body[-40:]:
            role = str(message.get("role") or "?")
            content = message.get("content")
            if isinstance(content, list):
                text = " ".join(
                    str(block.get("text") or block.get("type") or "")
                    for block in content
                    if isinstance(block, dict)
                )
            else:
                text = str(content or "")
            text = " ".join(text.split())
            if len(text) > 900:
                text = text[:899] + "…"
            calls = message.get("tool_calls") or []
            if calls:
                names = ", ".join(
                    str((call.get("function") or {}).get("name") or "tool")
                    for call in calls
                    if isinstance(call, dict)
                )
                text = (text + f" [tools: {names}]").strip()
            if text:
                lines.append(f"- {role}: {text}")
        return "\n".join(lines) or "No earlier details were available."

    async def _turn(self) -> bool:
        request_started = time.perf_counter()
        request: dict[str, Any] = {
            "model": self.config.model,
            "messages": self.messages,
            "tools": self.tools.schemas(),
            "tool_choice": "auto",
            "temperature": self.config.temperature,
            "stream": True,
        }
        if self._usage_supported is False:
            stream = await self.client.chat.completions.create(**request)
        else:
            try:
                stream = await self.client.chat.completions.create(
                    **request, stream_options={"include_usage": True}
                )
                self._usage_supported = True
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                text = str(exc).lower()
                unsupported = self._usage_supported is None and (
                    status in {400, 422} or "stream_options" in text
                )
                if not unsupported:
                    raise
                # Some OpenAI-compatible servers don't know stream_options.
                self._usage_supported = False
                stream = await self.client.chat.completions.create(**request)

        content: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        started = False
        first_token_at: float | None = None
        usage_tokens: int | None = None
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        total_tokens: int | None = None
        cached_tokens = 0

        async for chunk in stream:
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                raw_completion = getattr(usage, "completion_tokens", None)
                if isinstance(raw_completion, int):
                    completion_tokens = raw_completion
                    usage_tokens = raw_completion
                raw_prompt = getattr(usage, "prompt_tokens", None)
                if isinstance(raw_prompt, int):
                    prompt_tokens = raw_prompt
                raw_total = getattr(usage, "total_tokens", None)
                if isinstance(raw_total, int):
                    total_tokens = raw_total
                details = getattr(usage, "prompt_tokens_details", None)
                raw_cached = getattr(details, "cached_tokens", None) if details else None
                if isinstance(raw_cached, int):
                    cached_tokens = raw_cached

            if not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue

            piece = getattr(delta, "content", None)
            if piece:
                if first_token_at is None:
                    first_token_at = time.perf_counter()
                if not started:
                    started = True
                    await self.ui.assistant_start()
                content.append(piece)
                await self.ui.assistant_delta(piece)

            for tc in getattr(delta, "tool_calls", None) or []:
                slot = calls.setdefault(
                    tc.index,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.id:
                    slot["id"] = tc.id
                fn = getattr(tc, "function", None)
                if fn is not None:
                    if fn.name:
                        slot["function"]["name"] += fn.name
                    if fn.arguments:
                        slot["function"]["arguments"] += fn.arguments

        duration = time.perf_counter() - request_started
        if prompt_tokens is None:
            prompt_tokens = estimate_tokens(self.messages)
        if completion_tokens is None and usage_tokens is not None:
            completion_tokens = usage_tokens
        if total_tokens is None:
            total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

        self.last_prompt_tokens = int(prompt_tokens or 0)
        self.last_usage = {
            "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0),
            "total_tokens": int(total_tokens or 0),
            "cached_tokens": int(cached_tokens or 0),
        }
        self.total_prompt_tokens += int(prompt_tokens or 0)
        self.total_completion_tokens += int(completion_tokens or 0)
        turn_cost = 0.0
        try:
            pricing = model_cost(self.config.model, self.config.base_url)
            if pricing:
                turn_cost = float(
                    cost_estimate(
                        pricing,
                        int(prompt_tokens or 0),
                        int(completion_tokens or 0),
                        cached_tokens,
                    )
                )
        except Exception:
            turn_cost = 0.0
        self.total_cost += turn_cost

        if started:
            notify = getattr(self.ui, "assistant_meta", None)
            if notify is not None:
                await notify(
                    {
                        "model": self.config.model,
                        "duration": duration,
                        "ttft": (first_token_at - request_started)
                        if first_token_at is not None
                        else None,
                        "tokens": usage_tokens or completion_tokens,
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": total_tokens,
                        "cached_tokens": cached_tokens,
                        "cost": turn_cost,
                        "context": self.context_info(),
                    }
                )
            await self.ui.assistant_end()
        await self._notify_context()

        text = "".join(content).strip()
        ordered = [calls[i] for i in sorted(calls) if calls[i]["function"]["name"]]

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": text or None}
        if ordered:
            for idx, call in enumerate(ordered):
                if not call["id"]:
                    call["id"] = f"call_{idx}"
            assistant_msg["tool_calls"] = ordered
        self.messages.append(assistant_msg)

        if not ordered:
            return False

        for call in ordered:
            name = call["function"]["name"]
            raw_args = call["function"]["arguments"]
            try:
                parsed = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                parsed = {}
            await self.ui.tool_start(name, parsed if isinstance(parsed, dict) else {})

            result = await self.tools.execute(name, raw_args)
            await self.ui.tool_end(name, result.ok, result.text)

            self.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result.text,
                }
            )
        return True


def _message_transcript(message: dict[str, Any], index: int) -> str:
    role = str(message.get("role") or "?")
    content = message.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            kind = block.get("type")
            if kind == "text":
                parts.append(str(block.get("text") or ""))
            elif kind == "image_url":
                parts.append("[image]")
            else:
                parts.append(str(block.get("text") or block.get("type") or ""))
        text = "\n".join(part for part in parts if part)
    else:
        text = str(content or "")

    extra = ""
    calls = message.get("tool_calls") or []
    if calls:
        rendered = []
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            rendered.append(
                f"{function.get('name') or 'tool'}({function.get('arguments') or ''})"
            )
        if rendered:
            extra = "\nTool calls: " + "; ".join(rendered)
    return f"### {index}. {role}\n{text}{extra}\n"


def _split_transcript(body: list[dict[str, Any]], token_budget: int) -> list[str]:
    """Split a transcript into model-sized chunks without losing ordering."""
    char_budget = max(8_000, int(token_budget * 3.5))
    blocks = [_message_transcript(message, index + 1) for index, message in enumerate(body)]
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for block in blocks:
        if current and size + len(block) > char_budget:
            chunks.append("\n".join(current))
            current = []
            size = 0
        if len(block) > char_budget:
            # Keep huge tool outputs readable but bounded.
            block = block[:char_budget] + "\n… [truncated for summary]"
        current.append(block)
        size += len(block)
    if current:
        chunks.append("\n".join(current))
    return chunks or ["(empty conversation)"]


def _friendly_error(exc: Exception, config: Config) -> str:
    name = type(exc).__name__
    text = str(exc) or name

    if "insufficient_quota" in text or "quota" in text.lower():
        return "⚠ API quota exceeded. Check your provider billing/limits."
    if "401" in text or "invalid_api_key" in text or "Unauthorized" in text:
        return (
            "⚠ Authentication failed (401). The selected provider has no valid "
            "key — press F2 to pick a model, or sign in to OpenCode again if you "
            "use a free model."
        )
    if "404" in text or "model_not_found" in text:
        return (
            f"⚠ Model '{config.model}' was not found at the endpoint. "
            "Press F2 to choose another model."
        )
    if "Connection" in name or "connect" in text.lower() or "timed out" in text.lower():
        endpoint = config.base_url or "api.openai.com"
        return (
            f"⚠ Cannot reach {endpoint}. Is the server running and the URL correct?"
        )
    if "tool" in text.lower() and ("support" in text.lower() or "function" in text.lower()):
        return (
            "⚠ This model/endpoint rejected the tool schema. "
            "Choose a model with function-calling support."
        )
    return f"⚠ {name}: {text}"

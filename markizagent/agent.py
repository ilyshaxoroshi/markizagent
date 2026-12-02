"""The agent loop: streams model output, runs tools, feeds results back."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Protocol

from openai import AsyncOpenAI

from .attachments import Attachment
from .config import Config
from .tools import SCHEMAS, Tools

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

    def set_model(self, model: str) -> None:
        self.config.model = model

    def reconfigure(self, model: str, base_url: str | None, api_key: str | None) -> None:
        """Switch model/endpoint without losing the conversation."""
        self.config.model = model
        self.config.base_url = base_url
        self.config.api_key = api_key or ""
        self.client = self._make_client()
        self._usage_supported = None
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0]["content"] = self.config.system_prompt()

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

        for _step in range(max(1, self.config.max_steps)):
            try:
                used_tools = await self._turn()
            except Exception as exc:
                self.last_error = _friendly_error(exc, self.config)
                await self.ui.assistant_start()
                await self.ui.assistant_delta(self.last_error)
                await self.ui.assistant_end()
                # Drop the dangling user message so context stays valid.
                if self.messages and self.messages[-1].get("role") == "user":
                    pass
                return
            if not used_tools:
                return

        note = (
            f"⚠ Reached the step limit ({self.config.max_steps}). "
            "Ask me to continue if the task isn't finished."
        )
        await self.ui.assistant_start()
        await self.ui.assistant_delta(note)
        await self.ui.assistant_end()

    async def _turn(self) -> bool:
        request_started = time.perf_counter()
        request: dict[str, Any] = {
            "model": self.config.model,
            "messages": self.messages,
            "tools": SCHEMAS,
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

        async for chunk in stream:
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                completion_tokens = getattr(usage, "completion_tokens", None)
                if isinstance(completion_tokens, int):
                    usage_tokens = completion_tokens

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
                        "tokens": usage_tokens,
                    }
                )
            await self.ui.assistant_end()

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


def _friendly_error(exc: Exception, config: Config) -> str:
    name = type(exc).__name__
    text = str(exc) or name

    if "insufficient_quota" in text or "quota" in text.lower():
        return "⚠ API quota exceeded. Check your provider billing/limits."
    if "401" in text or "invalid_api_key" in text or "Unauthorized" in text:
        return (
            "⚠ Authentication failed (401). Set MARKIZ_API_KEY in .env "
            "and restart MarkizAgent."
        )
    if "404" in text or "model_not_found" in text:
        return (
            f"⚠ Model '{config.model}' was not found at the endpoint. "
            "Check MARKIZ_MODEL / MARKIZ_BASE_URL."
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

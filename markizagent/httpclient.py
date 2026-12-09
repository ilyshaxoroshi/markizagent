"""Minimal stdlib HTTP client for OpenAI-compatible endpoints.

Used only when the ``openai`` SDK is not installed — notably on Android
(Termux), where its Rust dependencies (pydantic-core, jiter) are painful to
build. The surface mirrors what ``agent.py`` and ``providers.py`` actually
use: ``chat.completions.create`` (streaming and not) and ``models.list``,
returning attribute-style namespaces like the SDK does.
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from types import SimpleNamespace
from typing import Any

DEFAULT_BASE_URL = "https://api.openai.com/v1"


class FallbackAPIError(RuntimeError):
    """HTTP error carrying a status_code, like openai.APIStatusError."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _namespace_usage(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return None
    details = raw.get("prompt_tokens_details") or {}
    return SimpleNamespace(
        prompt_tokens=raw.get("prompt_tokens"),
        completion_tokens=raw.get("completion_tokens"),
        total_tokens=raw.get("total_tokens"),
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=details.get("cached_tokens") if isinstance(details, dict) else None
        ),
    )


def _tool_call_delta(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return SimpleNamespace(index=0, id=None, function=SimpleNamespace(name=None, arguments=None))
    fn = raw.get("function") or {}
    return SimpleNamespace(
        index=int(raw.get("index") or 0),
        id=raw.get("id"),
        function=SimpleNamespace(name=fn.get("name"), arguments=fn.get("arguments")),
    )


def _chunk_from_json(data: dict[str, Any]) -> Any:
    choices = []
    for raw_choice in data.get("choices") or []:
        delta_raw = raw_choice.get("delta") or {}
        choices.append(
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=delta_raw.get("content"),
                    tool_calls=[_tool_call_delta(tc) for tc in delta_raw.get("tool_calls") or []],
                )
            )
        )
    return SimpleNamespace(choices=choices, usage=_namespace_usage(data.get("usage")))


def _response_from_json(data: dict[str, Any]) -> Any:
    choices = []
    for raw_choice in data.get("choices") or []:
        message = raw_choice.get("message") or {}
        calls = []
        for tc in message.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            calls.append(
                SimpleNamespace(
                    id=tc.get("id"),
                    type=tc.get("type") or "function",
                    function=SimpleNamespace(name=fn.get("name"), arguments=fn.get("arguments")),
                )
            )
        choices.append(
            SimpleNamespace(
                message=SimpleNamespace(content=message.get("content"), tool_calls=calls)
            )
        )
    return SimpleNamespace(choices=choices, usage=_namespace_usage(data.get("usage")))


class _Completions:
    def __init__(self, client: "FallbackClient") -> None:
        self._client = client

    async def create(self, **kwargs: Any) -> Any:
        payload = {k: v for k, v in kwargs.items() if v is not None}
        if payload.get("stream"):
            response = await asyncio.to_thread(
                self._client._open_stream, "/chat/completions", payload
            )
            return self._client._stream_chunks(response)
        data = await asyncio.to_thread(
            self._client._post_json, "/chat/completions", payload
        )
        return _response_from_json(data)


class _Models:
    def __init__(self, client: "FallbackClient") -> None:
        self._client = client

    async def list(self) -> Any:
        data = await asyncio.to_thread(self._client._get_json, "/models")
        items = []
        for item in data.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                items.append(SimpleNamespace(id=str(item["id"])))
        return SimpleNamespace(data=items)


class _Chat:
    def __init__(self, client: "FallbackClient") -> None:
        self.completions = _Completions(client)


class FallbackClient:
    """AsyncOpenAI-shaped client built on urllib (blocking IO in threads)."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 180.0,
        max_retries: int = 0,
    ) -> None:
        self.api_key = api_key or ""
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = float(timeout) if timeout else 180.0
        self.chat = _Chat(self)
        self.models = _Models(self)

    async def close(self) -> None:
        return None

    # -- transport ------------------------------------------------------------
    def _headers(self, content: bool = True) -> dict[str, str]:
        headers = {"Content-Type": "application/json"} if content else {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, path: str, payload: dict[str, Any] | None) -> urllib.request.Request:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        return urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers=self._headers(payload is not None),
            method="POST" if payload is not None else "GET",
        )

    @staticmethod
    def _raise_for_http(exc: urllib.error.HTTPError) -> FallbackAPIError:
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        message = f"HTTP {exc.code}: {detail}".strip().rstrip(":").strip()
        return FallbackAPIError(message or f"HTTP {exc.code}", status_code=exc.code)

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(self._request(path, payload), timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as exc:
            raise self._raise_for_http(exc) from exc
        except urllib.error.URLError as exc:
            raise FallbackAPIError(f"Connection error: {exc.reason}") from exc

    def _get_json(self, path: str) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(self._request(path, None), timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError as exc:
            raise self._raise_for_http(exc) from exc
        except urllib.error.URLError as exc:
            raise FallbackAPIError(f"Connection error: {exc.reason}") from exc

    def _open_stream(self, path: str, payload: dict[str, Any]) -> Any:
        """Open the SSE response eagerly so HTTP errors raise at create() time."""
        try:
            return urllib.request.urlopen(
                self._request(path, payload), timeout=self.timeout
            )
        except urllib.error.HTTPError as exc:
            raise self._raise_for_http(exc) from exc
        except urllib.error.URLError as exc:
            raise FallbackAPIError(f"Connection error: {exc.reason}") from exc

    def _stream_chunks(self, response: Any) -> Any:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()

        def produce() -> None:
            try:
                for raw in response:
                    if isinstance(raw, bytes):
                        line = raw.decode("utf-8", errors="replace")
                    else:
                        line = str(raw)
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_text = line[len("data:"):].strip()
                    if data_text == "[DONE]":
                        break
                    try:
                        parsed = json.loads(data_text)
                    except ValueError:
                        continue
                    chunk = _chunk_from_json(parsed)
                    loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except Exception as exc:  # noqa: BLE001 - surfaced to the consumer
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)
                try:
                    response.close()
                except Exception:
                    pass

        asyncio.get_running_loop().run_in_executor(None, produce)

        async def generate() -> Any:
            while True:
                item = await queue.get()
                if item is None:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item

        return generate()

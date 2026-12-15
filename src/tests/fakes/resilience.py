"""Тестовая оснастка устойчивости (T11.4): chaos, мини-сервер и replay-транспорт.

Всё работает без внешней сети: мини-сервер слушает только ``127.0.0.1`` и
отдаёт заранее заданные ответы ``chat/completions``, а :class:`ReplayTransport`
читает локальную JSONL-трассу.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Optional

from prokop.providers.errors import ProviderError
from prokop.providers.profile import ProviderProfile
from prokop.trace.reader import read_events
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig


class ReplayCaptureError(ValueError):
    """Трасса недостаточна для воспроизведения (нужен ``trace.capture: full``)."""


class FaultInjectingTransport(ModelTransport):
    """Транспорт-возмутитель: по сценарию отдаёт ошибки/ответы или делегирует.

    Элемент ``script``: :class:`BaseException` (поднимается), ``ModelResponse``
    (возвращается), словарь ``{"category": ..., "status": ...}`` (становится
    :class:`ProviderError`) или ``None`` — вызов уходит во ``inner``.
    """

    def __init__(
        self,
        inner: Any = None,
        script: Optional[list[Any]] = None,
        *,
        profile: Optional[ProviderProfile] = None,
    ) -> None:
        if profile is None:
            profile = getattr(inner, "profile", None) or ProviderProfile(name="fault")
        super().__init__(profile)
        self.inner = inner
        self.script = list(script or [])
        self.requests: list[TransportConfig] = []
        self.calls = 0
        self.api_key = getattr(inner, "api_key", None)

    @property
    def handles_retries(self) -> bool:  # type: ignore[override]
        return bool(getattr(self.inner, "handles_retries", False))

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        self.requests.append(config)
        item = self.script.pop(0) if self.script else None
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, Mapping):
            raise ProviderError(
                str(item.get("category") or "transient"),
                status=item.get("status"),
                retry_after=item.get("retry_after"),
                provider=self.profile.name,
                message=str(item.get("message") or ""),
            )
        if isinstance(item, ModelResponse):
            return item
        if self.inner is None:
            return ModelResponse(content="fault: ok")
        return await self.inner.call(config)

    async def close(self) -> None:
        if self.inner is not None and hasattr(self.inner, "close"):
            await self.inner.close()


class MiniChatServer:
    """Мини-сервер ``chat/completions`` на стандартной библиотеке (loopback)."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self._queue: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("MiniChatServer не запущен")
        port = self._server.server_address[1]
        return f"http://{self.host}:{port}/v1"

    def enqueue(
        self,
        content: str = "ok",
        *,
        status: int = 200,
        headers: Optional[dict[str, str]] = None,
        body: Any = None,
        model: str = "mini-model",
        tool_calls: Optional[list[dict[str, Any]]] = None,
        finish_reason: str = "stop",
        usage: Optional[dict[str, int]] = None,
    ) -> None:
        if body is None:
            message: dict[str, Any] = {"role": "assistant", "content": content}
            if tool_calls:
                message["tool_calls"] = [
                    {
                        "id": call.get("id") or f"call-{index}",
                        "type": "function",
                        "function": {
                            "name": call.get("name"),
                            "arguments": json.dumps(
                                call.get("arguments") or {}, ensure_ascii=False
                            ),
                        },
                    }
                    for index, call in enumerate(tool_calls)
                ]
                message["content"] = None
            body = {
                "id": "chatcmpl-mini",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": finish_reason,
                    }
                ],
            }
            if status < 400:
                body["usage"] = usage or {"prompt_tokens": 3, "completion_tokens": 2}
        self._queue.append(
            {"status": int(status), "body": body, "headers": dict(headers or {})}
        )

    def enqueue_error(
        self,
        status: int,
        *,
        text: str = "error",
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self._queue.append(
            {
                "status": int(status),
                "body": text,
                "headers": dict(headers or {}),
                "raw": True,
            }
        )

    def start(self) -> "MiniChatServer":
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = {}
                owner.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "json": payload,
                    }
                )
                if owner._queue:
                    entry = owner._queue.pop(0)
                else:
                    entry = {
                        "status": 500,
                        "body": "mini-server: сценарий исчерпан",
                        "headers": {},
                        "raw": True,
                    }
                status = entry["status"]
                body = entry["body"]
                if isinstance(body, (dict, list)):
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    content_type = "application/json"
                else:
                    data = str(body).encode("utf-8")
                    content_type = "text/plain; charset=utf-8"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                for name, value in entry.get("headers", {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                data = b'{"data": []}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer((self.host, 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "MiniChatServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def _response_from_payload(payload: Mapping[str, Any]) -> ModelResponse:
    return ModelResponse(
        content=payload.get("content"),
        tool_calls=list(payload.get("tool_calls") or []),
        reasoning=payload.get("reasoning"),
        finish_reason=payload.get("finish_reason"),
        tokens_in=int(payload.get("tokens_in") or 0),
        tokens_out=int(payload.get("tokens_out") or 0),
        model=payload.get("model"),
        provider=payload.get("provider"),
        usage_present=bool(payload.get("usage_present", False)),
    )


class ReplayTransport(ModelTransport):
    """Воспроизводит ответы модели из трассы с ``trace.capture: full``.

    Каждое событие ``model_call`` должно содержать записанный ``response``
    (словарь полей :class:`ModelResponse`). Если захват был ``redacted`` или
    ``metadata``, ответа в событии нет — транспорт отказывается запускаться и
    явно указывает, что нужен ``trace.capture: full``.
    """

    handles_retries = True

    def __init__(
        self,
        trace_path: Path | str,
        profile: Optional[ProviderProfile] = None,
    ) -> None:
        super().__init__(profile or ProviderProfile(name="replay"))
        self.trace_path = Path(trace_path)
        self.calls = 0
        self._responses: list[ModelResponse] = []
        self._errors: list[Optional[ProviderError]] = []
        for event in read_events(self.trace_path):
            if event.get("type") != "model_call":
                continue
            error_category = event.get("error_category")
            raw = event.get("response")
            if isinstance(raw, Mapping):
                self._responses.append(_response_from_payload(raw))
                self._errors.append(None)
                continue
            if error_category:
                self._responses.append(None)  # type: ignore[arg-type]
                self._errors.append(
                    ProviderError(str(error_category), provider=self.profile.name)
                )
                continue
            raise ReplayCaptureError(
                "ReplayTransport: в трассе нет ответа модели "
                "(нужен trace.capture: full)"
            )
        if not self._responses:
            raise ReplayCaptureError(
                "ReplayTransport: в трассе нет событий model_call "
                "(нужен trace.capture: full)"
            )

    async def call(self, config: TransportConfig) -> ModelResponse:
        index = self.calls
        self.calls += 1
        if index >= len(self._responses):
            raise ProviderError(
                "invalid",
                provider=self.profile.name,
                message="ReplayTransport: записанные ответы закончились",
            )
        error = self._errors[index]
        if error is not None:
            raise error
        return self._responses[index]

    async def close(self) -> None:
        return None


__all__ = [
    "FaultInjectingTransport",
    "MiniChatServer",
    "ReplayCaptureError",
    "ReplayTransport",
]

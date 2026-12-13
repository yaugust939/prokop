"""Стаб MCP-трекера: JSON-RPC поверх HTTP на стандартной библиотеке.

Нужен, чтобы проверять режим ``mcp`` без внешнего трекера и без сети:
сервер поднимается в потоке этого же процесса, наружу ничего не уходит.

Протокол — минимальный JSON-RPC 2.0 (``POST`` на любой путь):

- ``task_add``    → ``{"result": {"id": <num>}}`` (id выдаёт трекер);
- ``task_update`` → ``{"result": {"id": <num>}}`` (id из запроса);
- иное           → ``{"error": {...}}``.

Поведения (``behaviour``):

- ``ok``      — обычные ответы (по умолчанию);
- ``error``   — JSON-RPC ошибка на любой метод;
- ``drop``    — соединение рвётся без ответа (сетевая ошибка у клиента);
- ``no_id``   — успех без id в результате (проверка «своего id не придумываем»).

Запуск вручную: ``python fake_tracker_mcp.py --port 8771``.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

#: Номер, с которого стаб начинает выдавать id задач.
FIRST_ID = 101

BEHAVIOURS = ("ok", "error", "drop", "no_id")


class RpcFailure(Exception):
    """Внутренняя ошибка стаба, превращается в JSON-RPC ``error``."""


class FakeTracker:
    """HTTP-сервер стаба в отдельном потоке.

    Использование::

        with FakeTracker() as tracker:
            reporter.report_task(mode="mcp", url=tracker.url, ...)
            assert tracker.methods == ["task_add"]
    """

    def __init__(self, behaviour: str = "ok", *, host: str = "127.0.0.1") -> None:
        if behaviour not in BEHAVIOURS:
            raise ValueError(f"неизвестное поведение: {behaviour}")
        self.behaviour = behaviour
        self.host = host
        self.requests: list[dict[str, Any]] = []
        self.tasks: dict[int, dict[str, Any]] = {}
        self._next_id = FIRST_ID
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # --- жизненный цикл -------------------------------------------------

    def start(self) -> str:
        """Запустить сервер и вернуть базовый URL (``.../s/fin-memory``)."""
        server = ThreadingHTTPServer((self.host, 0), _make_handler(self))
        server.daemon_threads = True
        server.tracker = self  # type: ignore[attr-defined]
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        """Остановить сервер (безопасно вызывать дважды)."""
        server, thread = self._server, self._thread
        self._server = self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> "FakeTracker":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    @property
    def url(self) -> str:
        assert self._server is not None, "сервер не запущен"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/s/fin-memory"

    # --- наблюдение за вызовами ------------------------------------------

    @property
    def methods(self) -> list[str]:
        """Методы JSON-RPC в порядке вызовов."""
        with self._lock:
            return [item["request"].get("method", "") for item in self.requests]

    @property
    def params(self) -> list[dict[str, Any]]:
        """Параметры вызовов в порядке обращений."""
        with self._lock:
            return [item["request"].get("params") or {} for item in self.requests]

    # --- обработка запроса ------------------------------------------------

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        """Обработать JSON-RPC запрос и вернуть ``result``."""
        method = request.get("method")
        params = request.get("params") or {}
        if not isinstance(params, dict):
            raise RpcFailure("params должен быть объектом")

        if method == "task_add":
            if self.behaviour == "no_id":
                return {"ok": True}
            with self._lock:
                new_id = self._next_id
                self._next_id += 1
                self.tasks[new_id] = dict(params)
            return {"id": new_id}

        if method == "task_update":
            task_id = params.get("task_id", params.get("id"))
            if not isinstance(task_id, int):
                raise RpcFailure("task_update без task_id")
            with self._lock:
                if task_id not in self.tasks:
                    raise RpcFailure(f"задача #{task_id} не найдена")
                self.tasks[task_id].update(params)
            return {"id": task_id}

        raise RpcFailure(f"метод не поддержан: {method}")


def _make_handler(tracker: FakeTracker) -> type[BaseHTTPRequestHandler]:
    """Собрать класс обработчика, привязанный к конкретному стабу."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "FakeTracker/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:  # тишина в тестах
            return

        def _send(self, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 - имя задаёт http.server
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                request = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "parse error"},
                    }
                )
                return
            if not isinstance(request, dict):
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "invalid request"},
                    }
                )
                return

            with tracker._lock:
                tracker.requests.append({"path": self.path, "request": request})

            if tracker.behaviour == "drop":
                # Соединение рвётся без ответа: клиент видит сетевую ошибку.
                self.close_connection = True
                return
            if tracker.behaviour == "error":
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": request.get("id"),
                        "error": {"code": -32000, "message": "трекер отказал"},
                    }
                )
                return
            try:
                result = tracker.handle(request)
            except RpcFailure as exc:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": request.get("id"),
                        "error": {"code": -32601, "message": str(exc)},
                    }
                )
                return
            self._send({"jsonrpc": "2.0", "id": request.get("id"), "result": result})

    return Handler


def main(argv: Optional[list[str]] = None) -> int:
    """Запустить стаб вручную (для ручных проверок и отладки)."""
    parser = argparse.ArgumentParser(description="Стаб MCP-трекера (JSON-RPC/HTTP)")
    parser.add_argument("--port", type=int, default=8771, help="порт (по умолчанию 8771)")
    parser.add_argument("--behaviour", choices=BEHAVIOURS, default="ok")
    args = parser.parse_args(argv)

    tracker = FakeTracker(args.behaviour)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), _make_handler(tracker))
    server.daemon_threads = True
    server.tracker = tracker  # type: ignore[attr-defined]
    print(f"fake tracker: http://127.0.0.1:{args.port}/s/fin-memory ({args.behaviour})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

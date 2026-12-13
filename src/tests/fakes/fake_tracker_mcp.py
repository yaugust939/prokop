"""Стаб MCP-трекера (fin-memory): HTTP + JSON-RPC + SSE на stdlib.

Стаб повторяет контракт живого fin-memory 1.29.x, снятый зондом:

- обязательный ``Accept: application/json, text/event-stream`` (иначе 406);
- ``initialize`` → заголовок ``Mcp-Session-Id``, ответ SSE-потоком;
- ``notifications/initialized`` → 202 без тела;
- без ``Mcp-Session-Id`` любой ``tools/call`` → 400 «Missing session ID»;
- инструменты: ``task_add`` (``description`` обязателен, ``priority`` —
  целое 0..2, ``status`` — ``active|waiting|done|blocked``), ``task_update``
  (``task_id`` — целое), ``tasks_list``;
- статусы: ``active``→«Активные»/``[~]``, ``waiting``→«Ожидают»/``[ ]``,
  ``done``→«Готово»/``[x]``, прочее (в т.ч. ``blocked``) — «Ожидают» (как у
  живого сервера);
- id в тексте ответа: ``OK: #1001 добавлена в «Активные» …``.

Поведения (``behaviour``): ``ok``, ``error`` (JSON-RPC ошибка на ``tools/call``),
``drop`` (соединение рвётся), ``no_id`` (успех без ``#id``).

Запуск вручную: ``python fake_tracker_mcp.py --port 8771``.
"""

from __future__ import annotations

import argparse
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

#: Номер, с которого стаб выдаёт id задач.
FIRST_ID = 1001

BEHAVIOURS = ("ok", "error", "drop", "no_id")

#: Обязательная пара типов в ``Accept`` (иначе сервер отвечает 406).
REQUIRED_ACCEPT = ("application/json", "text/event-stream")

#: Статус MCP → (раздел трекера, маркер строки). Неизвестный статус — «Ожидают».
SECTIONS: dict[str, tuple[str, str]] = {
    "active": ("Активные", "~"),
    "waiting": ("Ожидают", " "),
    "done": ("Готово", "x"),
}
DEFAULT_SECTION = ("Ожидают", " ")

#: Схемы инструментов (как в живом трекере, сокращённо).
TOOLS: list[dict[str, Any]] = [
    {
        "name": "task_add",
        "description": "Завести задачу в глобальный трекер (id выдаётся автоматически)",
        "inputSchema": {
            "type": "object",
            "properties": {
                "description": {"type": "string"},
                "priority": {"type": "integer"},
                "executor": {"type": "string"},
                "status": {"type": "string"},
                "tracker": {"type": "string"},
            },
            "required": ["description"],
        },
    },
    {
        "name": "task_update",
        "description": "Обновить задачу: статус active|waiting|done|blocked и/или комментарий",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "status": {"type": "string"},
                "comment": {"type": "string"},
                "tracker": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "tasks_list",
        "description": "Список задач из глобального трекера",
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string"}, "limit": {"type": "integer"}},
        },
    },
]


def _section(status: Any) -> tuple[str, str]:
    return SECTIONS.get(str(status or ""), DEFAULT_SECTION)


class FakeTracker:
    """HTTP-сервер стаба в отдельном потоке.

    Использование::

        with FakeTracker() as tracker:
            result = reporter.report_task(mode="mcp", url=tracker.url, ...)
            assert tracker.tools_called == ["task_add"]
    """

    def __init__(self, behaviour: str = "ok", *, host: str = "127.0.0.1") -> None:
        if behaviour not in BEHAVIOURS:
            raise ValueError(f"неизвестное поведение: {behaviour}")
        self.behaviour = behaviour
        self.host = host
        self.calls: list[dict[str, Any]] = []      # все POST-запросы
        self.tasks: dict[int, dict[str, Any]] = {}
        self.sessions: set[str] = set()
        self._next_id = FIRST_ID
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # --- жизненный цикл -------------------------------------------------

    def start(self) -> str:
        """Запустить сервер и вернуть базовый URL (``.../s/fin-memory``)."""
        server = ThreadingHTTPServer((self.host, 0), _make_handler(self))
        server.daemon_threads = True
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
        return f"http://127.0.0.1:{port}/s/fin-memory" if host in ("127.0.0.1", "0.0.0.0") \
            else f"http://{host}:{port}/s/fin-memory"

    # --- наблюдение за вызовами ------------------------------------------

    def record(self, call: dict[str, Any]) -> None:
        with self._lock:
            self.calls.append(call)

    @property
    def methods(self) -> list[str]:
        """Методы JSON-RPC в порядке вызовов (initialize, tools/call, …)."""
        with self._lock:
            return [call["method"] for call in self.calls]

    @property
    def tools_called(self) -> list[str]:
        """Имена инструментов, вызванных через ``tools/call``."""
        with self._lock:
            return [
                (call.get("params") or {}).get("name", "")
                for call in self.calls
                if call["method"] == "tools/call"
            ]

    @property
    def tool_arguments(self) -> list[dict[str, Any]]:
        """Аргументы вызовов ``tools/call`` в порядке обращений."""
        with self._lock:
            return [
                (call.get("params") or {}).get("arguments") or {}
                for call in self.calls
                if call["method"] == "tools/call"
            ]

    def new_session(self) -> str:
        session = uuid.uuid4().hex
        with self._lock:
            self.sessions.add(session)
        return session

    # --- инструменты ------------------------------------------------------

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Выполнить инструмент: вернуть (текст, isError)."""
        if name == "task_add":
            return self._task_add(arguments)
        if name == "task_update":
            return self._task_update(arguments)
        if name == "tasks_list":
            return self._tasks_list(arguments)
        return f"ERROR: ValueError: Unknown tool: {name}", False

    def _task_add(self, arguments: dict[str, Any]) -> tuple[str, bool]:
        description = arguments.get("description")
        if not isinstance(description, str) or not description:
            return "Input validation error: 'description' is a required property", True
        priority = arguments.get("priority", 1)
        if not isinstance(priority, int) or isinstance(priority, bool):
            return f"Input validation error: {priority!r} is not of type 'integer'", True
        executor = str(arguments.get("executor") or "финдиректор")
        status = str(arguments.get("status") or "waiting")
        section, marker = _section(status)
        if self.behaviour == "no_id":
            return f"OK: задача добавлена в «{section}» (трекер prokop)", False
        with self._lock:
            task_id = self._next_id
            self._next_id += 1
            self.tasks[task_id] = {
                "id": task_id,
                "description": description,
                "status": status,
                "priority": priority,
                "executor": executor,
            }
        line = f"- [{marker}] P{priority} · {executor} · {description} (#{task_id})"
        return f"OK: #{task_id} добавлена в «{section}» (трекер prokop): {line}", False

    def _task_update(self, arguments: dict[str, Any]) -> tuple[str, bool]:
        task_id = arguments.get("task_id")
        if not isinstance(task_id, int) or isinstance(task_id, bool):
            return f"Input validation error: {task_id!r} is not of type 'integer'", True
        status = arguments.get("status")
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                return f"ERROR: задача #{task_id} не найдена в трекере «prokop»", False
            if status is not None:
                task["status"] = str(status)
            current = task["status"]
        section, _marker = _section(current)
        return f"OK: #{task_id} обновлена, трекер «prokop», раздел «{section}»", False

    def _tasks_list(self, arguments: dict[str, Any]) -> tuple[str, bool]:
        limit = arguments.get("limit")
        with self._lock:
            tasks = sorted(self.tasks.values(), key=lambda item: item["id"], reverse=True)
        if isinstance(limit, int) and limit > 0:
            tasks = tasks[:limit]
        lines = [
            f"- [{_section(task['status'])[1]}] P{task['priority']} · "
            f"{task['executor']} · {task['description']} (#{task['id']})"
            for task in tasks
        ]
        return "\n".join(lines) or "трекер пуст", False


def _make_handler(tracker: FakeTracker) -> type[BaseHTTPRequestHandler]:
    """Собрать обработчик, привязанный к конкретному стабу."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "FakeTracker/0.2"
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:  # тишина в тестах
            return

        # --- ответы ---

        def _send_json(
            self,
            code: int,
            payload: Optional[dict[str, Any]],
            *,
            session: Optional[str] = None,
        ) -> None:
            body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if session:
                self.send_header("Mcp-Session-Id", session)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_sse(
            self, payload: dict[str, Any], *, session: Optional[str] = None
        ) -> None:
            body = (
                "event: message\ndata: "
                + json.dumps(payload, ensure_ascii=False)
                + "\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Content-Length", str(len(body)))
            if session:
                self.send_header("Mcp-Session-Id", session)
            self.end_headers()
            self.wfile.write(body)

        # --- запрос ---

        def do_POST(self) -> None:  # noqa: N802 - имя задаёт http.server
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            accept = self.headers.get("Accept") or ""
            session = self.headers.get("Mcp-Session-Id")
            try:
                request = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"jsonrpc": "2.0", "id": None,
                                      "error": {"code": -32700, "message": "parse error"}})
                return
            if not isinstance(request, dict):
                self._send_json(400, {"jsonrpc": "2.0", "id": None,
                                      "error": {"code": -32600, "message": "invalid request"}})
                return

            request_id = request.get("id")
            method = request.get("method")
            params = request.get("params") or {}
            tracker.record(
                {
                    "path": self.path,
                    "method": method,
                    "params": params,
                    "accept": accept,
                    "session": session,
                }
            )

            # Контракт fin-memory: без обоих типов в Accept — 406.
            missing = [kind for kind in REQUIRED_ACCEPT if kind not in accept]
            if missing:
                self._send_json(
                    406,
                    {
                        "jsonrpc": "2.0",
                        "id": "server-error",
                        "error": {
                            "code": -32600,
                            "message": (
                                "Not Acceptable: Client must accept both "
                                "application/json and text/event-stream"
                            ),
                        },
                    },
                )
                return

            if tracker.behaviour == "drop":
                # Соединение рвётся без ответа: клиент видит сетевую ошибку.
                self.close_connection = True
                return

            if method == "initialize":
                new_session = tracker.new_session()
                self._send_sse(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": {"name": "fin-memory", "version": "1.29.1-stub"},
                        },
                    },
                    session=new_session,
                )
                return

            if method == "notifications/initialized":
                self._send_json(202, None)
                return

            if not session or session not in tracker.sessions:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": "server-error",
                        "error": {"code": -32600, "message": "Bad Request: Missing session ID"},
                    },
                )
                return

            if tracker.behaviour == "error":
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32000, "message": "трекер отказал"},
                    },
                )
                return

            if method == "tools/list":
                self._send_sse(
                    {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}},
                    session=session,
                )
                return

            if method == "tools/call":
                name = str((params or {}).get("name") or "")
                arguments = (params or {}).get("arguments") or {}
                text, is_error = tracker.call_tool(name, arguments)
                self._send_sse(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "isError": is_error,
                        },
                    },
                    session=session,
                )
                return

            self._send_sse(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"метод не поддержан: {method}"},
                },
                session=session,
            )

    return Handler


def main(argv: Optional[list[str]] = None) -> int:
    """Запустить стаб вручную (ручные проверки и отладка)."""
    parser = argparse.ArgumentParser(description="Стаб MCP-трекера fin-memory")
    parser.add_argument("--port", type=int, default=8771, help="порт (по умолчанию 8771)")
    parser.add_argument("--behaviour", choices=BEHAVIOURS, default="ok")
    args = parser.parse_args(argv)

    tracker = FakeTracker(args.behaviour)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), _make_handler(tracker))
    server.daemon_threads = True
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

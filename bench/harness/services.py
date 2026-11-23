"""Mock-сервисы для задач бенчмарка: локальный HTTP на свободном порту.

Каждый сервис поднимается на `127.0.0.1:0` (порт выбирает ОС), пишет журнал
запросов в JSONL и гасится после прогона. Внешних адресов нет: задачи видят
только `http://127.0.0.1:<port>`.

Журнал — одна JSON-строка на запрос:

    {"ts": "<ISO-8601 UTC>", "method": "GET", "path": "/latest", "status": 200}

Менеджер поднимает набор сервисов из `task.services`, возвращает карту URL и
путей журналов и гарантированно останавливает всё в `finally` раннера.
Параллельные прогоны получают разные порты (порт 0) и разные каталоги журналов.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

JOURNAL_ENCODING = "utf-8"


class ServiceError(RuntimeError):
    """Неизвестный сервис или сбой его запуска."""


class MockService:
    """Базовый сервис: ThreadingHTTPServer, порт 0, журнал запросов JSONL."""

    name = "mock"

    def __init__(self, journal_path: Path | str) -> None:
        self.journal_path = Path(journal_path)
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------- запуск
    def start(self) -> "MockService":
        if self._server is not None:
            return self
        self.journal_path.write_text("", encoding=JOURNAL_ENCODING)
        handler = self._make_handler()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"{self.name}-http",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server, self._thread = None, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)

    def __enter__(self) -> "MockService":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # ---------------------------------------------------------------- доступ
    @property
    def url(self) -> str:
        if self._server is None:
            raise ServiceError(f"{self.name}: сервис не запущен")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def port(self) -> int:
        if self._server is None:
            raise ServiceError(f"{self.name}: сервис не запущен")
        return int(self._server.server_address[1])

    # -------------------------------------------------------------- ответы
    def respond(self, method: str, path: str, query: dict, body: bytes):
        """Вернуть (status, headers, payload, content_type). Переопределяется."""
        return 404, {}, b"not found", "text/plain; charset=utf-8"

    def record(self, method: str, path: str, status: int) -> None:
        entry = {
            "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
            "method": method,
            "path": path,
            "status": int(status),
        }
        with self._lock:
            with open(self.journal_path, "a", encoding=JOURNAL_ENCODING, newline="\n") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def read_journal(self) -> list[dict]:
        if not self.journal_path.is_file():
            return []
        rows: list[dict] = []
        for line in self.journal_path.read_text(encoding=JOURNAL_ENCODING).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return rows

    # --------------------------------------------------------------- handler
    def _make_handler(self):
        service = self

        class _Handler(BaseHTTPRequestHandler):
            def _dispatch(self) -> None:
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                status, headers, payload, content_type = service.respond(
                    self.command, parsed.path, parse_qs(parsed.query), body
                )
                service.record(self.command, parsed.path, status)
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                for key, value in (headers or {}).items():
                    self.send_header(str(key), str(value))
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802 - имя задано BaseHTTPRequestHandler
                self._dispatch()

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch()

            def log_message(self, *args) -> None:  # noqa: D401 - тишина в тестах
                return

        return _Handler


def _json(status: int, data) -> tuple:
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return status, {}, payload, "application/json; charset=utf-8"


def _html(status: int, text: str) -> tuple:
    return status, {}, text.encode("utf-8"), "text/html; charset=utf-8"


class ReleaseApi(MockService):
    """GET `/latest` → фиксированный релиз."""

    name = "release_api"

    RELEASE = {
        "version": "2.3.1",
        "name": "prokop-bench release",
        "url": "https://example.invalid/releases/2.3.1",
        "published_at": "2026-01-15",
    }

    def respond(self, method: str, path: str, query: dict, body: bytes):
        if method == "GET" and path == "/latest":
            return _json(200, self.RELEASE)
        return _json(404, {"error": "not found", "path": path})


class Site(MockService):
    """GET `/` и `/next` → HTML-страницы; `/` — каталог с товаром Widget Pro."""

    name = "site"

    PAGES = {
        "/": "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<title>Widget Store — Catalog</title></head><body>"
        "<h1>Мок-сайт</h1>"
        "<p>Widget Store catalog. All prices in USD.</p>"
        "<table id=\"catalog\"><thead><tr><th>SKU</th><th>Name</th>"
        "<th>Price</th><th>Stock</th></tr></thead><tbody>"
        "<tr><td>W-1001</td><td>Basic Widget</td><td>$4.99</td><td>120</td></tr>"
        "<tr><td>W-1002</td><td>Deluxe Widget</td><td>$9.75</td><td>80</td></tr>"
        "<tr><td>W-1003</td><td>Widget Pro</td><td>$27.40</td><td>45</td></tr>"
        "<tr><td>W-1004</td><td>Widget Max</td><td>$49.99</td><td>15</td></tr>"
        "</tbody></table></body></html>",
        "/next": "<!doctype html><html><body><h1>Вторая страница</h1>"
        "<p>Ответ для второй страницы</p></body></html>",
    }

    def respond(self, method: str, path: str, query: dict, body: bytes):
        if method == "GET" and path in self.PAGES:
            return _html(200, self.PAGES[path])
        return _html(404, "<!doctype html><html><body>not found</body></html>")


class FlakyApi(MockService):
    """Первые два запроса → 500, затем 200. Счётчик на экземпляр."""

    name = "flaky_api"
    FAIL_FIRST = 2

    def __init__(self, journal_path: Path | str) -> None:
        super().__init__(journal_path)
        self._count = 0

    def respond(self, method: str, path: str, query: dict, body: bytes):
        with self._lock:
            self._count += 1
            attempt = self._count
        if attempt <= self.FAIL_FIRST:
            return _json(500, {"error": "temporary failure", "attempt": attempt})
        return _json(200, {"ok": True, "attempt": attempt})


class PagedApi(MockService):
    """GET `/items?page=1|2` → две страницы."""

    name = "paged_api"

    PAGES = {
        1: {"page": 1, "items": ["alpha", "beta", "gamma"], "next": 2},
        2: {"page": 2, "items": ["delta", "epsilon"], "next": None},
    }

    def respond(self, method: str, path: str, query: dict, body: bytes):
        if method != "GET" or path != "/items":
            return _json(404, {"error": "not found", "path": path})
        raw = (query.get("page") or ["1"])[0]
        try:
            page = int(raw)
        except (TypeError, ValueError):
            return _json(400, {"error": "page must be an integer"})
        if page not in self.PAGES:
            return _json(404, {"error": "page not found", "page": page})
        return _json(200, self.PAGES[page])


SERVICE_CLASSES = {
    "release_api": ReleaseApi,
    "site": Site,
    "flaky_api": FlakyApi,
    "paged_api": PagedApi,
}


def available_services() -> tuple[str, ...]:
    return tuple(SERVICE_CLASSES)


@dataclass
class ServiceHandle:
    name: str
    url: str
    journal_path: Path


class ServiceManager:
    """Поднять сервисы задачи, вернуть URL/журналы, остановить всё в `finally`."""

    def __init__(self, journal_dir: Path | str) -> None:
        self.journal_dir = Path(journal_dir)
        self._services: dict[str, MockService] = {}

    def start(self, names) -> dict[str, ServiceHandle]:
        for name in names or []:
            key = str(name)
            if key in self._services:
                continue
            cls = SERVICE_CLASSES.get(key)
            if cls is None:
                self.stop()
                raise ServiceError(
                    f"неизвестный сервис {key!r}; доступны: "
                    + ", ".join(sorted(SERVICE_CLASSES))
                )
            journal = self.journal_dir / f"{key}.jsonl"
            self._services[key] = cls(journal).start()
        return self.handles()

    def handles(self) -> dict[str, ServiceHandle]:
        return {
            name: ServiceHandle(
                name=name,
                url=service.url,
                journal_path=service.journal_path,
            )
            for name, service in self._services.items()
        }

    def urls(self) -> dict[str, str]:
        return {name: handle.url for name, handle in self.handles().items()}

    def journal_paths(self) -> dict[str, Path]:
        return {name: handle.journal_path for name, handle in self.handles().items()}

    def environment(self) -> dict[str, str]:
        """Переменные для валидатора и адаптера: `BENCH_SERVICE_<NAME>_{URL,JOURNAL}`."""
        env: dict[str, str] = {}
        for name, handle in self.handles().items():
            key = str(name).upper()
            env[f"BENCH_SERVICE_{key}_URL"] = handle.url
            env[f"BENCH_SERVICE_{key}_JOURNAL"] = str(handle.journal_path)
        return env

    def stop(self) -> None:
        services = list(self._services.values())
        self._services.clear()
        for service in services:
            try:
                service.stop()
            except Exception:  # noqa: BLE001 - остановка не должна ронять прогон
                continue

    def __enter__(self) -> "ServiceManager":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

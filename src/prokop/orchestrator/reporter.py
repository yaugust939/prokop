"""Отчётность в трекер задач (этап 2 — режимы трекера).

Формат строки файлового трекера:
``- [статус] P<0..2> · <исполнитель> · <описание> (#id)``
статусы: ``[ ]`` ожидает, ``[~]`` в работе, ``[x]`` готово, ``[!]`` заблокировано.

Режимы (``PROKOP_TRACKER_MODE``):

- ``off``  — трекер не трогаем вовсе; результат ``skipped`` (строку пишет
  вызывающий в свой лог);
- ``file`` — строка в ``<project>/.prokop/tasks.md`` (или ``PROKOP_TRACKER``)
  под межпроцессной блокировкой; при ``PROKOP_TRACKER_READONLY=1`` запись
  запрещена — зеркало только для чтения не портим;
- ``mcp``  — MCP-трекер по ``PROKOP_TRACKER_URL`` (stdlib ``urllib``,
  ``Accept: application/json, text/event-stream``, сессия ``Mcp-Session-Id``,
  инструменты ``task_add``/``task_update``, ответ SSE); id задачи выдаёт трекер,
  статусы переводятся в ``active|waiting|done|blocked``. Сетевая ошибка не
  исключение, а результат ``blocked``.

Локальный id ``#id = max+1`` выдаётся **только** при явном
``allow_local_ids=True``. По умолчанию id приходит от трекера (режим ``mcp``),
а в файловом режиме строка без id не пишется (``blocked``) — иначе два
процесса одновременно посчитали бы один и тот же max+1.

Запись атомарная: чтение → правка → временный файл + ``os.replace`` под
``_FileLock`` (паттерн ``prokop/cron/store.py``) и локальным ``RLock`` —
файловая блокировка не различает потоки одного процесса, а оркестратор
многопоточный.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

from prokop.cron.store import _FileLock, LOCK_TIMEOUT_SECONDS
from prokop.home import DEFAULT_PROFILE, home_dir, profile_name, root_dir

#: Имя переменной окружения, переопределяющей путь к глобальному трекеру.
ENV_TRACKER = "PROKOP_TRACKER"
#: Режим трекера: ``off`` / ``file`` / ``mcp``.
ENV_MODE = "PROKOP_TRACKER_MODE"
#: Признак «трекер только для чтения»: запись запрещена.
ENV_READONLY = "PROKOP_TRACKER_READONLY"
#: Адрес MCP-трекера (JSON-RPC поверх HTTP).
ENV_URL = "PROKOP_TRACKER_URL"
#: Таймаут обращения к MCP-трекеру, секунды.
ENV_TIMEOUT = "PROKOP_TRACKER_TIMEOUT"

MODE_OFF = "off"
MODE_FILE = "file"
MODE_MCP = "mcp"
MODES: tuple[str, ...] = (MODE_OFF, MODE_FILE, MODE_MCP)
#: Режим по умолчанию — историческое поведение (файловый трекер).
DEFAULT_MODE = MODE_FILE

#: Итог записи: строка записана.
RESULT_WRITTEN = "written"
#: Итог записи: писать нельзя/не удалось (read-only, ошибка, трекер не дал id).
RESULT_BLOCKED = "blocked"
#: Итог записи: режим ``off`` — трекер не трогали.
RESULT_SKIPPED = "skipped"

#: Адрес MCP-трекера по умолчанию (fin-memory).
DEFAULT_TRACKER_URL = "http://127.0.0.1:8771/s/fin-memory"
#: Таймаут обращения к MCP-трекеру по умолчанию, секунды.
DEFAULT_TIMEOUT = 5.0

#: Шаблон строки трекера.
#: ``P{1,2}`` — совместимость с историческими строками ``PP1`` (до 0.1.1).
_TRACKER_LINE_RE = re.compile(
    r"^-\s*\[(?P<status>[\s~x!])\]\s*"
    r"P{1,2}(?P<priority>[0-2])\s*·\s*"
    r"(?P<executor>[^·]+?)\s*·\s*"
    r"(?P<description>.*?)\s*\(#(?P<id>\d+)\)\s*$"
)

#: Шаблон поиска строки по id в конце.
_ID_SUFFIX_RE = re.compile(r"\(#(?P<id>\d+)\)\s*$")

STATUS_WAITING = " "
STATUS_RUNNING = "~"
STATUS_DONE = "x"
STATUS_BLOCKED = "!"

#: Локальный маркер строки трекера → имя статуса MCP-трекера.
_LOCAL_TO_TRACKER: dict[str, str] = {
    STATUS_WAITING: "waiting",
    STATUS_RUNNING: "active",
    STATUS_DONE: "done",
    STATUS_BLOCKED: "blocked",
}

#: Имя статуса MCP-трекера → локальный маркер строки трекера.
_TRACKER_TO_LOCAL: dict[str, str] = {
    name: marker for marker, name in _LOCAL_TO_TRACKER.items()
}

#: Значения, считающиеся «да» для флагов окружения.
_TRUTHY = frozenset({"1", "true", "yes", "on", "да"})

#: Сериализация потоков одного процесса: ``_FileLock`` различает процессы,
#: но не потоки (на POSIX возможен flock на уже удалённом inode).
_THREAD_LOCK = threading.RLock()


class TrackerError(Exception):
    """Ошибка работы с трекером."""


@dataclass
class TrackerResult:
    """Итог записи в трекер: чем закончилось и почему."""

    ok: bool
    status: str                      # written | blocked | skipped
    mode: str
    task_id: Optional[int] = None
    reason: Optional[str] = None

    @property
    def blocked(self) -> bool:
        return self.status == RESULT_BLOCKED

    @property
    def written(self) -> bool:
        return self.status == RESULT_WRITTEN


# --- настройки режима ------------------------------------------------------


def tracker_mode(explicit: Optional[str] = None) -> str:
    """Режим трекера: явный аргумент → ``PROKOP_TRACKER_MODE`` → ``file``."""
    raw = explicit if explicit is not None else os.environ.get(ENV_MODE)
    value = (raw or "").strip().lower() or DEFAULT_MODE
    if value not in MODES:
        raise TrackerError(
            f"неизвестный режим трекера: {value!r} (допустимо: {', '.join(MODES)})"
        )
    return value


def tracker_readonly() -> bool:
    """Трекер помечен «только для чтения» (``PROKOP_TRACKER_READONLY``)."""
    return (os.environ.get(ENV_READONLY) or "").strip().lower() in _TRUTHY


def tracker_url() -> str:
    """Адрес MCP-трекера (``PROKOP_TRACKER_URL`` или fin-memory по умолчанию)."""
    return (os.environ.get(ENV_URL) or "").strip() or DEFAULT_TRACKER_URL


def tracker_timeout() -> float:
    """Таймаут MCP-трекера в секундах (``PROKOP_TRACKER_TIMEOUT``)."""
    raw = (os.environ.get(ENV_TIMEOUT) or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


# --- файловый трекер -------------------------------------------------------


def global_tracker() -> Path:
    """Путь к глобальному трекеру PROKOP.

    Приоритет: ``PROKOP_TRACKER`` → трекер профиля. Профиль ``default`` живёт
    в корне штаба (``~/.prokop/tasks.md``) — именно этот файл читает MCP-трекер
    fin-memory (``tracker: prokop``); непустой ``PROKOP_PROFILE`` даёт
    ``~/.prokop/<профиль>/tasks.md``. Корень учитывает ``PROKOP_HOME``,
    поэтому тесты и изолированные прогоны не трогают живой трекер.
    """
    override = os.environ.get(ENV_TRACKER)
    if override:
        return Path(override).expanduser()
    if profile_name() == DEFAULT_PROFILE:
        return root_dir() / "tasks.md"
    return home_dir() / "tasks.md"


def resolve_tracker(project: Optional[str]) -> Path:
    """Трекер для проекта: ``<проект>/.prokop/tasks.md``, иначе глобальный."""
    if project:
        candidate = Path(project) / ".prokop" / "tasks.md"
        if candidate.exists():
            return candidate
    return global_tracker()


@contextmanager
def locked_tracker(path: Path, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Блокировка трекера: поток внутри процесса + межпроцессный ``_FileLock``.

    ``_FileLock`` не различает потоки одного процесса, а MCP-сервер
    оркестратора пишет из нескольких потоков сразу — поэтому сверху стоит
    ``RLock`` (реентерабельный: вложенная запись не блокирует сама себя).

    Не взяли блокировку за ``timeout`` → ``TrackerError`` (``ACQUIRE_FAILED``):
    писать без блокировки нельзя, иначе строки теряются.
    """
    with _THREAD_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        lock = _FileLock(lock_path, timeout=timeout)
        if not lock.acquire():
            raise TrackerError(
                f"ACQUIRE_FAILED: блокировка {lock_path.name} не взята за {timeout:g} с"
            )
        try:
            yield
        finally:
            lock.release()


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return text.splitlines()


def _write_lines_atomic(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(lines)
    if payload and not payload.endswith("\n"):
        payload += "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _find_line_index(lines: list[str], task_id: int) -> Optional[int]:
    for i, line in enumerate(lines):
        m = _ID_SUFFIX_RE.search(line)
        if m and int(m.group("id")) == task_id:
            return i
    return None


def _max_task_id(lines: list[str]) -> int:
    max_id = 0
    for line in lines:
        m = _ID_SUFFIX_RE.search(line)
        if m:
            max_id = max(max_id, int(m.group("id")))
    return max_id


def _normalize_priority(priority: str) -> str:
    """Приоритет в цифру: ``P1`` / ``p1`` / ``1`` → ``1``.

    Защита от двойного префикса: до 0.1.1 ``_build_line`` давал ``PP1``,
    из-за чего ``_TRACKER_LINE_RE`` не находил строку и обновление статуса
    молча не срабатывало.
    """
    value = (priority or "1").strip().upper()
    return value[1:] if value.startswith("P") else value


def _build_line(status: str, priority: str, executor: str, description: str, task_id: int) -> str:
    return f"- [{status}] P{_normalize_priority(priority)} · {executor} · {description} (#{task_id})"


def next_task_id(tracker: Optional[Path] = None) -> int:
    """Следующий свободный id файлового трекера (max + 1).

    Только для явного локального режима: по умолчанию id выдаёт трекер.
    """
    path = tracker or global_tracker()
    return _max_task_id(_read_lines(path)) + 1


def add_task_line(
    *,
    tracker: Optional[Path] = None,
    project: Optional[str] = None,
    status: str = STATUS_RUNNING,
    priority: str = "P1",
    executor: str = "прокопий",
    description: str,
    task_id: Optional[int] = None,
    allow_local_ids: bool = False,
) -> int:
    """Добавить строку задачи в файловый трекер (атомарно, под блокировкой).

    ``task_id=None`` требует явного ``allow_local_ids=True``: id считается
    как max+1 **внутри** блокировки. Без флага локальные id не выдаются —
    иначе два процесса получили бы один и тот же номер.
    """
    path = tracker or resolve_tracker(project)
    with locked_tracker(path):
        lines = _read_lines(path)
        if task_id is None:
            if not allow_local_ids:
                raise TrackerError(
                    "id задачи выдаёт трекер: локальные id запрещены без allow_local_ids"
                )
            task_id = _max_task_id(lines) + 1
        elif _find_line_index(lines, task_id) is not None:
            raise TrackerError(f"строка #{task_id} уже есть в трекере")
        lines.append(_build_line(status, priority, executor, description, task_id))
        _write_lines_atomic(path, lines)
    return task_id


def update_task_line(
    *,
    tracker: Optional[Path] = None,
    project: Optional[str] = None,
    task_id: int,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    executor: Optional[str] = None,
    description: Optional[str] = None,
) -> bool:
    """Обновить строку задачи по id (атомарно). Возвращает, найдена ли."""
    path = tracker or resolve_tracker(project)
    with locked_tracker(path):
        lines = _read_lines(path)
        idx = _find_line_index(lines, task_id)
        if idx is None:
            return False
        old = _TRACKER_LINE_RE.match(lines[idx])
        if not old:
            # Строка не в формате трекера — править нечего, ничего не пишем.
            return False
        new_status = status if status is not None else old.group("status")
        new_priority = priority if priority is not None else old.group("priority")
        new_executor = executor if executor is not None else old.group("executor")
        new_description = description if description is not None else old.group("description")
        lines[idx] = _build_line(
            new_status, new_priority, new_executor.strip(), new_description.strip(), task_id
        )
        _write_lines_atomic(path, lines)
    return True


# --- MCP-трекер (MCP поверх HTTP: JSON-RPC + SSE, stdlib) -------------------
#
# Живой fin-memory (1.29.x) требует:
# - ``Accept: application/json, text/event-stream`` — иначе HTTP 406;
# - ``initialize`` → заголовок ``Mcp-Session-Id``, затем ``notifications/
#   initialized``; без сессии ``tools/call`` даёт HTTP 400;
# - вызов инструмента — MCP ``tools/call`` с именем ``task_add`` /
#   ``task_update``; ответ приходит SSE-потоком (``data: {json}``);
# - статусы задачи — ``active|waiting|done|blocked`` (маркеры ``[~]``/``[ ]``
#   сам трекер выводит в тексте ответа), ``priority`` — целое 0..2;
# - id задачи возвращается текстом ``OK: #1733 добавлена …`` — парсим ``#id``.


class _McpError(TrackerError):
    """Ошибка обмена с MCP-трекером; ``code`` — HTTP-код, если он был."""

    def __init__(self, message: str, *, code: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code


#: Заголовок сессии MCP (сервер отдаёт его на ``initialize``).
SESSION_HEADER = "Mcp-Session-Id"

#: Версия протокола MCP, которую объявляем в ``initialize``.
MCP_PROTOCOL_VERSION = "2024-11-05"


def to_tracker_status(value: str) -> str:
    """Локальный статус/маркер → имя статуса MCP-трекера.

    ``' '``→``waiting``, ``'~'``→``active``, ``'x'``→``done``, ``'!'``→``blocked``;
    принимаются и канонические имена, и записи вида ``[~]``/``[ ]``.
    """
    raw = (value or " ").strip()
    if not raw:
        # Пробел — это маркер «ожидает»; strip() его съедает, поэтому раньше.
        return "waiting"
    if raw in _LOCAL_TO_TRACKER:
        return _LOCAL_TO_TRACKER[raw]
    if raw.startswith("[") and raw.endswith("]") and len(raw) == 3:
        marker = raw[1]
        if marker in _LOCAL_TO_TRACKER:
            return _LOCAL_TO_TRACKER[marker]
    lowered = raw.lower()
    if lowered in _TRACKER_TO_LOCAL:
        return lowered
    raise TrackerError(f"неизвестный статус задачи: {value!r}")


def from_tracker_status(value: str) -> str:
    """Имя статуса/маркер из ответа трекера → локальный маркер строки.

    Нужен для чтения ``tasks_list``/эха ответа: там статус приходит и как
    ``active``, и как готовая строка ``- [~] P1 · …``.
    """
    raw = (value or "").strip()
    lowered = raw.lower()
    if lowered in _TRACKER_TO_LOCAL:
        return _TRACKER_TO_LOCAL[lowered]
    if raw in _LOCAL_TO_TRACKER:
        return raw
    match = re.match(r"^-\s*\[(?P<marker>[\s~x!])\]", raw)
    if match:
        return match.group("marker")
    if raw.startswith("[") and raw.endswith("]") and len(raw) == 3:
        return raw[1]
    raise TrackerError(f"неизвестный статус трекера: {value!r}")


def _priority_int(priority: str) -> int:
    """Приоритет в целое 0..2: схема ``task_add`` ждёт ``integer``, не строку."""
    try:
        value = int(_normalize_priority(priority))
    except (TypeError, ValueError):
        return 1
    return min(2, max(0, value))


def _parse_sse(raw: str) -> Optional[dict[str, Any]]:
    """Достать JSON-RPC сообщение из SSE-потока (``data: {json}``)."""
    messages: list[dict[str, Any]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        data_lines = [
            line[len("data:"):].strip()
            for line in block.split("\n")
            if line.startswith("data:")
        ]
        if not data_lines:
            continue
        payload = "\n".join(data_lines).strip()
        if not payload:
            continue
        try:
            message = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict):
            messages.append(message)
    for message in messages:
        if "id" in message:
            return message
    return messages[0] if messages else None


def _mcp_post(
    url: str,
    payload: dict[str, Any],
    *,
    session: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """POST JSON-RPC в MCP-трекер: вернуть (сообщение, ``Mcp-Session-Id``).

    Понимает оба формата ответа: обычный JSON и SSE (``text/event-stream``),
    который отдаёт живой fin-memory.
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        # Оба типа обязательны: иначе MCP-сервер отвечает 406 Not Acceptable.
        "Accept": "application/json, text/event-stream",
    }
    if session:
        headers[SESSION_HEADER] = session
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            session_id = response.headers.get(SESSION_HEADER) or session
            content_type = (response.headers.get("Content-Type") or "").lower()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        message = _jsonrpc_error_text(detail) or f"HTTP {exc.code}"
        raise _McpError(f"трекер ответил HTTP {exc.code}: {message}", code=exc.code) from None
    except (urllib.error.URLError, OSError) as exc:
        raise _McpError(f"трекер недоступен: {exc.__class__.__name__}") from None

    if not raw.strip():
        return None, session_id
    message: Optional[dict[str, Any]]
    if "text/event-stream" in content_type or raw.lstrip().startswith("event:"):
        message = _parse_sse(raw)
        if message is None:
            raise _McpError("трекер вернул SSE без JSON-события")
    else:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise _McpError("трекер вернул не JSON") from None
        message = parsed if isinstance(parsed, dict) else None
        if message is None:
            raise _McpError("ответ трекера — не JSON-объект")
    return message, session_id


def _jsonrpc_error_text(raw: str) -> Optional[str]:
    """Текст ошибки из тела JSON-RPC ответа (для сообщения об исключении)."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw.strip()[:200] or None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)
        if error:
            return str(error)
    return None


def _mcp_session(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> str:
    """Пройти ``initialize`` и вернуть ``Mcp-Session-Id`` сессии."""
    message, session_id = _mcp_post(
        url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "prokop", "version": "0.2.0"},
            },
        },
        timeout=timeout,
    )
    _raise_on_rpc_error(message)
    if not session_id:
        raise _McpError("трекер не выдал Mcp-Session-Id")
    # Уведомление об окончании инициализации; тело и код не важны.
    try:
        _mcp_post(
            url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session=session_id,
            timeout=timeout,
        )
    except _McpError:
        pass
    return session_id


def _raise_on_rpc_error(message: Optional[dict[str, Any]]) -> None:
    if not message:
        return
    error = message.get("error")
    if error:
        text = error.get("message") if isinstance(error, dict) else error
        raise _McpError(f"трекер вернул ошибку: {text}")


def _mcp_tool_call(
    url: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> str:
    """Вызвать инструмент MCP-трекера и вернуть текст ответа."""
    session = _mcp_session(url, timeout=timeout)
    payload = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    try:
        message, _session = _mcp_post(url, payload, session=session, timeout=timeout)
    except _McpError as exc:
        # Сессия могла истечь: один повтор с новой сессией.
        if exc.code not in (400, 404):
            raise
        session = _mcp_session(url, timeout=timeout)
        message, _session = _mcp_post(url, payload, session=session, timeout=timeout)
    _raise_on_rpc_error(message)
    result = (message or {}).get("result") or {}
    if result.get("isError"):
        raise _McpError(f"трекер вернул ошибку инструмента: {_content_text(result)}")
    text = _content_text(result)
    if text.startswith("ERROR:") or text.startswith("Input validation error:"):
        # fin-memory отдаёт часть ошибок в тексте при isError=false.
        raise _McpError(f"трекер не выполнил {tool}: {text[:300]}")
    return text


def _content_text(result: dict[str, Any]) -> str:
    """Склеить ``content[].text`` ответа MCP-инструмента."""
    content = result.get("content") or []
    parts = [
        item.get("text", "")
        for item in content
        if isinstance(item, dict) and item.get("type", "text") == "text"
    ]
    return "\n".join(part for part in parts if part)


def _extract_id(value: Any) -> Optional[int]:
    """Достать id задачи из ответа трекера.

    Живой трекер отвечает текстом ``OK: #1733 добавлена …``, поэтому сначала
    ищем ``#<цифры>``, затем структурные варианты (``id``/``task_id``).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        match = re.search(r"#\s*(\d+)", text)
        if match:
            return int(match.group(1))
        try:
            return _extract_id(json.loads(text))
        except json.JSONDecodeError:
            return None
    if isinstance(value, dict):
        for key in ("id", "task_id", "taskId", "number"):
            if key in value:
                found = _extract_id(value[key])
                if found is not None:
                    return found
        for key in ("task", "result"):
            if isinstance(value.get(key), (dict, str)):
                found = _extract_id(value[key])
                if found is not None:
                    return found
        content = value.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    found = _extract_id(item["text"])
                    if found is not None:
                        return found
    return None


# --- единая точка отчёта ---------------------------------------------------


def report_task(
    *,
    description: Optional[str] = None,
    project: Optional[str] = None,
    status: str = STATUS_RUNNING,
    priority: str = "P1",
    executor: str = "прокопий",
    task_id: Optional[int] = None,
    allow_local_ids: bool = False,
    mode: Optional[str] = None,
    tracker: Optional[Path] = None,
    url: Optional[str] = None,
    timeout: Optional[float] = None,
) -> TrackerResult:
    """Отчитаться о задаче в трекер выбранного режима (не бросает на сети).

    ``task_id`` задан → обновление строки, не задан → новая задача, id
    выдаёт трекер (``mcp``) либо локальный счётчик при ``allow_local_ids``.
    При обновлении ``description=None`` сохраняет прежний текст.
    """
    current = tracker_mode(mode)
    if task_id is None and not (description or "").strip():
        return TrackerResult(
            ok=False,
            status=RESULT_BLOCKED,
            mode=current,
            task_id=None,
            reason="пустое описание задачи",
        )
    if current == MODE_OFF:
        return TrackerResult(
            ok=True,
            status=RESULT_SKIPPED,
            mode=current,
            task_id=task_id,
            reason="режим off: трекер не трогаем",
        )
    if tracker_readonly():
        return TrackerResult(
            ok=False,
            status=RESULT_BLOCKED,
            mode=current,
            task_id=task_id,
            reason=f"трекер только для чтения ({ENV_READONLY}=1): запись отменена",
        )
    if current == MODE_MCP:
        return _report_mcp(
            description=description,
            project=project,
            status=status,
            priority=priority,
            executor=executor,
            task_id=task_id,
            url=url or tracker_url(),
            timeout=timeout or tracker_timeout(),
        )
    return _report_file(
        description=description,
        project=project,
        status=status,
        priority=priority,
        executor=executor,
        task_id=task_id,
        allow_local_ids=allow_local_ids,
        tracker=tracker,
    )


def _report_file(
    *,
    description: Optional[str],
    project: Optional[str],
    status: str,
    priority: str,
    executor: str,
    task_id: Optional[int],
    allow_local_ids: bool,
    tracker: Optional[Path],
) -> TrackerResult:
    """Запись в файловый трекер: ``[~]`` новая строка, ``[x]``/``[!]`` — правка."""
    path = Path(tracker) if tracker else resolve_tracker(project)
    try:
        if task_id is None:
            new_id = add_task_line(
                tracker=path,
                status=status,
                priority=priority,
                executor=executor,
                description=description or "",
                allow_local_ids=allow_local_ids,
            )
        else:
            found = update_task_line(
                tracker=path,
                task_id=task_id,
                status=status,
                priority=priority,
                executor=executor,
                description=description,
            )
            if not found:
                return TrackerResult(
                    ok=False,
                    status=RESULT_BLOCKED,
                    mode=MODE_FILE,
                    task_id=task_id,
                    reason=f"строка #{task_id} не найдена в {path.name}",
                )
            new_id = task_id
    except TrackerError as exc:
        return TrackerResult(
            ok=False, status=RESULT_BLOCKED, mode=MODE_FILE, task_id=task_id, reason=str(exc)
        )
    except OSError as exc:
        return TrackerResult(
            ok=False,
            status=RESULT_BLOCKED,
            mode=MODE_FILE,
            task_id=task_id,
            reason=f"ошибка записи трекера: {exc.__class__.__name__}",
        )
    return TrackerResult(
        ok=True, status=RESULT_WRITTEN, mode=MODE_FILE, task_id=new_id, reason=str(path)
    )


def _report_mcp(
    *,
    description: Optional[str],
    project: Optional[str],
    status: str,
    priority: str,
    executor: str,
    task_id: Optional[int],
    url: str,
    timeout: float,
) -> TrackerResult:
    """Запись через MCP-трекер: id выдаёт трекер, локальный max+1 не считается.

    Проекта в схеме ``task_add`` нет (трекер глобальный), поэтому ``project``
    в MCP-запрос не уходит — это ограничение трекера, а не потеря данных.
    """
    del project  # схема task_add не знает проекта; в file-режиме он работает
    arguments: dict[str, Any] = {
        "status": to_tracker_status(status),
        "priority": _priority_int(priority),
        "executor": executor,
    }
    if description is not None:
        arguments["description"] = description
    if task_id is None:
        tool = "task_add"
    else:
        tool = "task_update"
        arguments["task_id"] = int(task_id)
    try:
        text = _mcp_tool_call(url, tool, arguments, timeout=timeout)
    except TrackerError as exc:
        return TrackerResult(
            ok=False, status=RESULT_BLOCKED, mode=MODE_MCP, task_id=task_id, reason=str(exc)
        )
    new_id = _extract_id(text)
    if new_id is None:
        # Своего id не придумываем: без номера от трекера строка бесполезна.
        return TrackerResult(
            ok=False,
            status=RESULT_BLOCKED,
            mode=MODE_MCP,
            task_id=task_id,
            reason=f"трекер не вернул id задачи: {text[:120]}",
        )
    return TrackerResult(
        ok=True, status=RESULT_WRITTEN, mode=MODE_MCP, task_id=new_id, reason=url
    )


__all__ = [
    "DEFAULT_MODE",
    "DEFAULT_TIMEOUT",
    "DEFAULT_TRACKER_URL",
    "ENV_MODE",
    "ENV_READONLY",
    "ENV_TIMEOUT",
    "ENV_TRACKER",
    "ENV_URL",
    "MODES",
    "MODE_FILE",
    "MODE_MCP",
    "MODE_OFF",
    "RESULT_BLOCKED",
    "RESULT_SKIPPED",
    "RESULT_WRITTEN",
    "SESSION_HEADER",
    "STATUS_BLOCKED",
    "STATUS_DONE",
    "STATUS_RUNNING",
    "STATUS_WAITING",
    "TrackerError",
    "TrackerResult",
    "add_task_line",
    "from_tracker_status",
    "global_tracker",
    "locked_tracker",
    "next_task_id",
    "report_task",
    "resolve_tracker",
    "to_tracker_status",
    "tracker_mode",
    "tracker_readonly",
    "tracker_timeout",
    "tracker_url",
    "update_task_line",
]

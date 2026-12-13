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
- ``mcp``  — JSON-RPC ``task_add``/``task_update`` на ``PROKOP_TRACKER_URL``
  (stdlib ``urllib``, таймаут); id задачи выдаёт трекер. Сетевая ошибка не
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

#: Каталог штаба PROKOP в домашнем каталоге пользователя (``~/.prokop``).
TRACKER_HOME = Path.home() / ".prokop"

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
    """Путь к глобальному трекеру PROKOP (без обращения к диску).

    Приоритет: ``PROKOP_TRACKER`` → ``~/.prokop/tasks.md``. Раскладка
    одинакова на всех платформах; личных абсолютных путей в ядре нет.
    """
    override = os.environ.get(ENV_TRACKER)
    if override:
        return Path(override).expanduser()
    return TRACKER_HOME / "tasks.md"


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
    """
    with _THREAD_LOCK:
        lock = _FileLock(path.with_suffix(path.suffix + ".lock"), timeout=timeout)
        acquired = lock.acquire()
        try:
            yield
        finally:
            if acquired:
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
    allow_local_ids: Optional[bool] = None,
) -> int:
    """Добавить строку задачи в файловый трекер (атомарно, под блокировкой).

    ``task_id=None`` требует ``allow_local_ids=True`` (или явного ``tracker``,
    т.е. прямого низкоуровневого вызова): id считается как max+1 **внутри**
    блокировки, иначе два процесса получили бы один и тот же номер.
    """
    path = tracker or resolve_tracker(project)
    local_ids = allow_local_ids if allow_local_ids is not None else tracker is not None
    with locked_tracker(path):
        lines = _read_lines(path)
        if task_id is None:
            if not local_ids:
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
            # Строка не парсится — дописываем статус в начало хвоста.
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


# --- MCP-трекер (JSON-RPC поверх HTTP, stdlib) -----------------------------


def _mcp_request(
    url: str,
    method: str,
    params: dict[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT,
    request_id: int = 1,
) -> Any:
    """Вызвать метод MCP-трекера и вернуть ``result`` ответа JSON-RPC.

    Сеть, таймаут, не-JSON и JSON-RPC-ошибка превращаются в ``TrackerError``
    (вызывающий делает из неё результат ``blocked``).
    """
    body = json.dumps(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as exc:
        raise TrackerError(f"трекер недоступен: {exc.__class__.__name__}") from None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise TrackerError("трекер вернул не JSON") from None
    if not isinstance(data, dict):
        raise TrackerError("ответ трекера — не JSON-объект")
    error = data.get("error")
    if error:
        message = error.get("message") if isinstance(error, dict) else error
        raise TrackerError(f"трекер вернул ошибку: {message}")
    return data.get("result")


def _extract_id(value: Any) -> Optional[int]:
    """Достать id задачи из ответа трекера (id/task_id/вложенный task/content)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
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
    """Запись через MCP-трекер: id выдаёт трекер, локальный max+1 не считается."""
    params: dict[str, Any] = {
        "project": project,
        "status": status,
        "priority": _normalize_priority(priority),
        "executor": executor,
    }
    if description is not None:
        params["description"] = description
    if task_id is None:
        method = "task_add"
    else:
        method = "task_update"
        params["task_id"] = task_id
    try:
        payload = _mcp_request(url, method, params, timeout=timeout)
    except TrackerError as exc:
        return TrackerResult(
            ok=False, status=RESULT_BLOCKED, mode=MODE_MCP, task_id=task_id, reason=str(exc)
        )
    new_id = _extract_id(payload)
    if new_id is None:
        # Своего id не придумываем: без номера от трекера строка бесполезна.
        return TrackerResult(
            ok=False,
            status=RESULT_BLOCKED,
            mode=MODE_MCP,
            task_id=task_id,
            reason="трекер не вернул id задачи",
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
    "STATUS_BLOCKED",
    "STATUS_DONE",
    "STATUS_RUNNING",
    "STATUS_WAITING",
    "TRACKER_HOME",
    "TrackerError",
    "TrackerResult",
    "add_task_line",
    "global_tracker",
    "locked_tracker",
    "next_task_id",
    "report_task",
    "resolve_tracker",
    "tracker_mode",
    "tracker_readonly",
    "tracker_timeout",
    "tracker_url",
    "update_task_line",
]

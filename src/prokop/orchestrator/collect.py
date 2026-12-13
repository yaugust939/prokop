"""Сбор и разбор результатов headless-сессии opencode (этап 1 — MVP).

Процесс ``opencode run --format json`` пишет в stdout NDJSON-поток событий.
``collect`` читает его построчно, копит последний текст ``message.updated``
и финальное событие ``result``. Таймаут по приоритету задачи; при таймауте
допускается одна повторная попытка с ``--fork`` (реализуется вызывающим
кодом через ``collect_once``), затем дерево процессов завершается
принудительно (``taskkill /T /F`` на Windows, ``killpg`` на POSIX).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

from prokop.orchestrator.spawn import SpawnConfig, spawn

#: Сообщение об отсутствии бинаря opencode. Не содержит значений окружения:
#: путь из ``OPENCODE_BIN`` в текст ошибки не попадает (утечка секретов).
NO_BINARY_MESSAGE = (
    "opencode не найден: задайте OPENCODE_BIN или установите npm-пакет"
)


class OrchestratorError(Exception):
    """Ошибка оркестратора при выполнении headless-сессии."""


@dataclass
class SessionResult:
    """Итог headless-сессии opencode."""

    result: Optional[str] = None        # финальный текстовый итог
    session_id: Optional[str] = None
    cost: Optional[float] = None
    tokens_input: Optional[int] = None
    tokens_output: Optional[int] = None
    duration_ms: Optional[int] = None
    last_text: Optional[str] = None     # последний текст message.updated
    timed_out: bool = False
    exit_code: Optional[int] = None
    events: list[dict] = field(default_factory=list)  # все разобранные события

    @property
    def ok(self) -> bool:
        return self.result is not None and not self.timed_out


def _kill_process_tree(pid: int) -> None:
    """Прибить процесс с деревом потомков.

    Windows — ``taskkill /T /F``; POSIX — сигнал группе процессов
    (``SIGKILL``, с откатом на ``SIGTERM`` там, где его нет).
    """
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
    else:
        import signal

        sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        try:
            os.killpg(os.getpgid(pid), sig)
        except (OSError, ProcessLookupError):
            try:
                os.kill(pid, sig)
            except OSError:
                return


def parse_ndjson_line(line: str) -> Optional[dict]:
    """Разобрать одну строку NDJSON; не-JSON строки (логи) игнорируются."""
    line = line.strip()
    if not line:
        return None
    # Возможный BOM/мусор в начале потока от обёртки консоли.
    if line.startswith("\ufeff"):
        line = line[1:]
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return None


def _is_result_event(event: dict) -> bool:
    return event.get("type") == "result"


def _is_message_updated(event: dict) -> bool:
    if event.get("type") != "message.updated":
        return False
    part = event.get("part") or {}
    return part.get("type") == "text" and isinstance(part.get("text"), str)


def _apply_event(result: SessionResult, event: dict) -> None:
    """Учесть одно разобранное событие в собираемом результате."""
    result.events.append(event)
    if _is_result_event(event):
        data = event.get("result") or {}
        if isinstance(data, dict):
            result.session_id = data.get("sessionId") or data.get("sessionID")
            result.cost = data.get("cost")
            tokens = data.get("tokens")
            if isinstance(tokens, dict):
                result.tokens_input = tokens.get("input")
                result.tokens_output = tokens.get("output")
            result.duration_ms = data.get("durationMs")
            text = data.get("result") or data.get("text")
            if isinstance(text, str) and text.strip():
                result.result = text
        elif isinstance(data, str) and data.strip():
            result.result = data
            result.session_id = event.get("sessionId") or event.get("sessionID")
    elif _is_message_updated(event):
        text = (event.get("part") or {}).get("text")
        if text:
            result.last_text = text


def _finish(result: SessionResult) -> SessionResult:
    """Достроить итог: session_id из любого события и текст-запасной итог."""
    if result.session_id is None:
        result.session_id = _extract_session_id(result.events)
    if result.result is None and result.last_text:
        # Финальное событие result могло не прийти — берём последний текст.
        result.result = result.last_text
    return result


def parse_stream(lines: Iterable[str]) -> SessionResult:
    """Разобрать готовый NDJSON-поток без запуска процесса.

    Нужен для проверки разбора на сохранённых логах и фикстурах: поведение
    то же, что в ``collect_once``, но без subprocess и сети.
    """
    result = SessionResult()
    for raw in lines:
        if not isinstance(raw, str):
            continue
        event = parse_ndjson_line(raw)
        if event is None:
            continue
        _apply_event(result, event)
    return _finish(result)


def collect_once(cfg: SpawnConfig) -> SessionResult:
    """Запустить headless-сессию и собрать результат (одна попытка).

    Читает stdout построчно до завершения процесса или таймаута. При
    таймауте завершает дерево процессов принудительно (``taskkill`` на
    Windows, ``killpg`` на POSIX) и помечает ``timed_out=True``.
    """
    proc, _binary = spawn(cfg)
    started = time.monotonic()
    timeout = cfg.timeout_seconds
    result = SessionResult(exit_code=None)

    # Финальный результат может прийти либо как событие "result",
    # либо последним текстовым сообщением; читаем до конца процесса.
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            event = parse_ndjson_line(raw)
            if event is not None:
                _apply_event(result, event)
            if time.monotonic() - started > timeout:
                raise TimeoutError("превышен таймаут headless-сессии")

        proc.wait(timeout=15)
        result.exit_code = proc.returncode
    except TimeoutError:
        result.timed_out = True
        _kill_process_tree(proc.pid)
    except (OSError, subprocess.TimeoutExpired) as exc:
        result.timed_out = True
        result.exit_code = -1
        _kill_process_tree(proc.pid)
        result.last_text = f"error: {exc}"

    return _finish(result)


def _extract_session_id(events: list[dict]) -> Optional[str]:
    for event in events:
        sid = event.get("sessionId") or event.get("sessionID")
        if sid:
            return sid
    return None


def retry_config(cfg: SpawnConfig, session_id: Optional[str] = None) -> SpawnConfig:
    """Конфиг повторной попытки: ``--fork`` только с сессией или ``--continue``.

    opencode принимает ``--fork`` лишь вместе с ``--session``/``--continue``:
    иначе повтор не форкает прерванную сессию, а падает на разборе аргументов.
    Поэтому сессия первой попытки подставляется явно (``--session <id>``),
    а при её отсутствии повтор идёт без ``--fork``.
    """
    data = dict(cfg.__dict__)
    sid = session_id or cfg.session_id
    if sid:
        data["session_id"] = sid
        data["fork"] = True
    elif cfg.continue_session:
        data["fork"] = True
    else:
        data["fork"] = False
    return SpawnConfig(**data)


def run_with_retry(cfg: SpawnConfig, *, max_attempts: int = 2) -> SessionResult:
    """Запуск с одной повторной попыткой ``--fork`` при таймауте.

    Первый запуск — с исходным конфигом; при ``timed_out`` повторно с
    ``fork=True`` — но только если известна ``session_id`` первой попытки
    либо включён ``--continue`` (см. ``retry_config``). Ошибка запуска
    (нет бинаря) бросается как ``OrchestratorError`` без значений окружения.
    """
    attempts = max(1, int(max_attempts))
    attempt = 0
    last: Optional[SessionResult] = None
    session_id = cfg.session_id
    while attempt < attempts:
        attempt += 1
        attempt_cfg = cfg if attempt == 1 else retry_config(cfg, session_id)
        try:
            last = collect_once(attempt_cfg)
        except FileNotFoundError:
            # Причина (в т.ч. путь из OPENCODE_BIN) в текст не попадает.
            raise OrchestratorError(NO_BINARY_MESSAGE) from None
        session_id = last.session_id or session_id
        if not last.timed_out:
            return last
    # Все попытки истекли по таймауту.
    assert last is not None
    return last

"""Detached-воркер оркестратора: одна задача из реестра — один процесс.

Запуск: ``python -m prokop.orchestrator.worker --task <id>``. Воркер берёт
задачу из ``orchestrator/tasks.json``, читает её промпт, выполняет headless-
сессию через ``collect.run_with_retry`` (с retry ``--fork``), пишет
NDJSON-лог ``orchestrator/logs/<task_id>.ndjson`` и ставит финальный статус
``done`` или ``blocked``. Код возврата: 0 — ``done``, 1 — ``blocked``/нет
задачи.

Процесс запускается отсоединённым (``launch``): закрытая консоль или
завершение вызывающего процесса не должны убивать задачу. Новых зависимостей
нет — только стандартная библиотека.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from prokop.orchestrator import tasks as registry
from prokop.orchestrator.collect import (
    NO_BINARY_MESSAGE,
    OrchestratorError,
    SessionResult,
    run_with_retry,
)
from prokop.orchestrator.spawn import SpawnConfig

#: Код возврата: задача завершена успешно.
EXIT_DONE = 0
#: Код возврата: задача заблокирована (ошибка, таймаут, нет задачи).
EXIT_BLOCKED = 1


def _utf8_stdio() -> None:
    """Привести stdout/stderr к UTF-8, иначе usage ломается в консоли Windows.

    Тот же приём, что ``prokop.cli.stdio.configure_stdio``, но без импорта
    тяжёлого ``prokop.cli``; ошибки перенастройки не фатальны.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError, LookupError, AttributeError):
            continue


def build_parser() -> argparse.ArgumentParser:
    """Парсер аргументов воркера (``--task`` обязателен)."""
    parser = argparse.ArgumentParser(
        prog="prokop.orchestrator.worker",
        description=(
            "Выполнить одну задачу оркестратора из реестра tasks.json: "
            "headless-сессия opencode, NDJSON-лог, статус done/blocked."
        ),
    )
    parser.add_argument(
        "--task",
        required=True,
        metavar="ID",
        help="идентификатор задачи из orchestrator/tasks.json",
    )
    return parser


def _append_event(log_path: Path, event: dict[str, Any]) -> None:
    """Дописать одно событие в NDJSON-лог задачи."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _write_result_log(log_path: Path, result: SessionResult) -> None:
    """Записать в лог события сессии и итоговую строку воркера."""
    for event in result.events:
        _append_event(log_path, event)
    _append_event(
        log_path,
        {
            "type": "worker.result",
            "ok": result.ok,
            "timed_out": result.timed_out,
            "exit_code": result.exit_code,
            "session_id": result.session_id,
            "cost": result.cost,
            "tokens": {"input": result.tokens_input, "output": result.tokens_output},
            "duration_ms": result.duration_ms,
        },
    )


def _blocked(
    task_id: str,
    log_path: Path,
    reason: str,
    *,
    path: Optional[Path] = None,
) -> int:
    """Зафиксировать блокировку задачи: строка в лог + статус в реестре."""
    _append_event(log_path, {"type": "worker.blocked", "reason": reason})
    registry.mark_blocked(task_id, path=path)
    return EXIT_BLOCKED


def run_task(task_id: str, *, path: Optional[Path] = None) -> int:
    """Выполнить задачу ``task_id``; вернуть код возврата процесса.

    Задача забирается атомарным переходом ``queued → running``: повторный
    запуск (второй ``launch`` или ручной ``--task``) не создаёт второй прогон
    и не перезапускает ``done``/``blocked``.
    """
    existing = registry.get(task_id, path=path)
    if existing is None:
        print(f"задача не найдена: {task_id}", file=sys.stderr)
        return EXIT_BLOCKED
    task = registry.claim(task_id, pid=os.getpid(), path=path)
    if task is None:
        print(
            f"задача {task_id} уже в статусе {existing.status}: повторный запуск отменён",
            file=sys.stderr,
        )
        return EXIT_BLOCKED

    log_path = Path(task.log_path) if task.log_path else registry.log_path_for(
        task.task_id, path=path
    )

    prompt_file = registry.prompt_path_for(task.task_id, path=path)
    try:
        prompt = prompt_file.read_text(encoding="utf-8")
    except OSError as exc:
        return _blocked(task.task_id, log_path, f"нет промпта: {exc.__class__.__name__}", path=path)
    if not prompt.strip():
        return _blocked(task.task_id, log_path, "пустой промпт", path=path)

    cfg = SpawnConfig(
        prompt=prompt,
        project=task.project,
        agent=task.agent or registry.DEFAULT_AGENT,
        title=f"prokop:{task.task_id}",
    )
    try:
        result = run_with_retry(cfg)
    except OrchestratorError as exc:
        # Текст ошибки уже без значений окружения (см. collect.NO_BINARY_MESSAGE).
        return _blocked(task.task_id, log_path, str(exc) or NO_BINARY_MESSAGE, path=path)
    except OSError as exc:
        return _blocked(task.task_id, log_path, f"ошибка запуска: {exc.__class__.__name__}", path=path)

    _write_result_log(log_path, result)
    if not result.ok:
        reason = "таймаут headless-сессии" if result.timed_out else "нет результата сессии"
        return _blocked(task.task_id, log_path, reason, path=path)

    registry.mark_done(
        task.task_id,
        session_id=result.session_id,
        cost=result.cost,
        tokens_input=result.tokens_input,
        tokens_output=result.tokens_output,
        path=path,
    )
    return EXIT_DONE


def launch(task_id: str) -> int:
    """Запустить воркер отсоединённым процессом и вернуть его pid.

    ``PROKOP_HOME``/``PROKOP_PROFILE`` и ``OPENCODE_BIN`` наследуются, поэтому
    воркер видит тот же реестр и тот же бинарь, что и вызывающий процесс.
    """
    cmd = [sys.executable, "-m", "prokop.orchestrator.worker", "--task", str(task_id)]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return proc.pid


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Точка входа ``python -m prokop.orchestrator.worker``."""
    _utf8_stdio()
    args = build_parser().parse_args(argv)
    return run_task(str(args.task))


if __name__ == "__main__":  # pragma: no cover - запуск как модуль
    sys.exit(main())

"""Журнал Task Engine: append-only JSONL ``tasks/journal/<task_id>.jsonl``.

Событие — одна строка JSON с полями ``seq`` (глобальный монотонный номер из
реестра), ``ts`` (ISO 8601 UTC), ``type``, ``task_id``, ``from_status``,
``to_status`` и дополнительными полями операции. Значения маскируются на
записи (:func:`prokop.security.redact.mask_payload`), поэтому секреты не
попадают ни в файл журнала, ни в последующие чтения.

Запись журнала — best-effort: ошибка ввода-вывода не роняет операцию над
задачей и не теряет данные реестра; в лог пишется предупреждение без значений
(только имя файла и класс ошибки).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

from prokop.security.redact import mask_payload
from prokop.tasks.model import validate_task_id

logger = logging.getLogger(__name__)

#: Имя подкаталога журналов в ``<профиль>/tasks/``.
JOURNAL_DIRNAME = "journal"


def journal_path(root: Path | str, task_id: str) -> Path:
    """Путь журнала задачи: ``<root>/journal/<task_id>.jsonl``."""
    validate_task_id(task_id)
    return Path(root) / JOURNAL_DIRNAME / f"{task_id}.jsonl"


class TaskJournal:
    """Append-only журнал событий задач (best-effort запись, чтение для показа)."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def path(self, task_id: str) -> Path:
        """Путь журнала задачи."""
        return journal_path(self.root, task_id)

    def append(
        self,
        task_id: str,
        type: str,
        *,
        seq: int,
        ts: str,
        from_status: Optional[str] = None,
        to_status: Optional[str] = None,
        **fields: Any,
    ) -> Optional[int]:
        """Дописать событие; вернуть ``seq`` или ``None`` при сбое записи.

        Секреты маскируются на записи. Ошибка файловой системы не поднимается
        выше (best-effort), а фиксируется предупреждением без значений полей.
        """
        path = self.path(task_id)
        event: dict[str, Any] = {
            "seq": int(seq),
            "ts": ts,
            "type": type,
            "task_id": task_id,
            "from_status": from_status,
            "to_status": to_status,
        }
        event.update(fields)
        safe = mask_payload(event)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(safe, ensure_ascii=False, sort_keys=True)
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            logger.warning(
                "tasks: журнал %s не записан (%s)", path.name, exc.__class__.__name__
            )
            return None
        return int(seq)

    def read(self, task_id: str) -> list[dict[str, Any]]:
        """Прочитать события задачи; битые строки пропускаются."""
        path = self.path(task_id)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                lines = handle.readlines()
        except FileNotFoundError:
            return []
        except OSError as exc:
            logger.warning(
                "tasks: журнал %s не прочитан (%s)", path.name, exc.__class__.__name__
            )
            return []
        events: list[dict[str, Any]] = []
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                events.append(data)
        return events


__all__ = ["JOURNAL_DIRNAME", "TaskJournal", "journal_path"]

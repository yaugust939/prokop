"""Прогоны: журнал хода, состояние и экспорт.

- :mod:`prokop.runs.store` — ``runs/<run_id>.jsonl`` (дописывание, курсор,
  инкрементальное чтение) и запись прогона в ``state.db``;
- :mod:`prokop.runs.state` — состояние хода в ``turns`` (сообщения,
  условная смена статуса);
- :mod:`prokop.runs.export` — сводный журнал ``journal/`` и карточка
  передачи ``handoff/``.

Секреты маскируются на записи события и повторно на экспорте: файл прогона
и карточка передачи безопасны для чтения и пересылки.
"""

from __future__ import annotations

from prokop.runs.export import (
    handoff_paths,
    handoff_payload,
    journal_path,
    to_handoff,
    to_journal,
)
from prokop.runs.state import (
    TurnState,
    claim,
    load,
    load_messages,
    message_from_dict,
    message_to_dict,
    save,
)
from prokop.runs.store import RunError, RunStore, log_path_for

__all__ = [
    "RunError",
    "RunStore",
    "TurnState",
    "claim",
    "handoff_paths",
    "handoff_payload",
    "journal_path",
    "load",
    "load_messages",
    "log_path_for",
    "message_from_dict",
    "message_to_dict",
    "save",
    "to_handoff",
    "to_journal",
]

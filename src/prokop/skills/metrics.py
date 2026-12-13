"""Счётчики использования навыков.

Хранилище — файл `.metrics.json` в корне навыков профиля
(``<профиль>/skills/.metrics.json``), чтобы переживать рестарт и не зависеть
от каталога конкретного навыка. Запись атомарная (``paths.replace_file``),
битый или отсутствующий файл считается пустым: метрики никогда не блокируют
доступ к навыкам.

Счётчики ведёт ядро:

* ``skill_view`` → ``use_count + 1`` и ``last_used = now``;
* ``skill_manage`` (create/edit/patch) → запись/``patch_count + 1``;
* ``skills_list`` ничего не инкрементирует.

Куратор решает об устаревании по этим счётчикам, а mtime — только fallback
для навыков, у которых записи ещё нет (legacy).
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from prokop.paths import replace_file

#: Имя файла метрик в корне навыков.
METRICS_FILENAME = ".metrics.json"

#: Версия схемы файла метрик.
SCHEMA_VERSION = 1

#: Поля записи навыка.
ENTRY_FIELDS = ("use_count", "patch_count", "last_used")


def metrics_path(root: Path) -> Path:
    """Путь к файлу метрик корня навыков."""
    return Path(root) / METRICS_FILENAME


def _read(root: Path) -> dict[str, Any]:
    """Сырое содержимое файла метрик; битый/нет → ``{}``."""
    path = metrics_path(root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _entry(raw: Any) -> dict[str, Any]:
    """Нормализовать запись счётчиков (чужие поля сохраняются)."""
    source = raw if isinstance(raw, dict) else {}
    entry = dict(source)
    entry["use_count"] = max(0, int(source.get("use_count", 0) or 0))
    entry["patch_count"] = max(0, int(source.get("patch_count", 0) or 0))
    try:
        entry["last_used"] = max(0.0, float(source.get("last_used", 0.0) or 0.0))
    except (TypeError, ValueError):
        entry["last_used"] = 0.0
    return entry


def load(root: Path) -> dict[str, dict[str, Any]]:
    """Счётчики всех навыков корня: ``{имя: запись}``."""
    raw = _read(root)
    skills = raw.get("skills")
    if not isinstance(skills, dict):
        return {}
    return {
        str(name): _entry(entry)
        for name, entry in skills.items()
        if isinstance(entry, dict)
    }


def save(root: Path, counters: dict[str, dict[str, Any]]) -> None:
    """Атомарно записать файл метрик."""
    directory = Path(root)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": SCHEMA_VERSION,
        "skills": {str(name): _entry(entry) for name, entry in counters.items()},
    }
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        replace_file(tmp_name, metrics_path(directory))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def record(
    root: Path,
    name: str,
    *,
    use: int = 0,
    patch: int = 0,
    last_used: Optional[float] = None,
    candidate_id: Optional[str] = None,
) -> dict[str, Any]:
    """Учесть активность навыка и вернуть его запись.

    ``last_used`` по умолчанию обновляется только для использования
    (``use > 0``); явное значение (в том числе ``0.0``) имеет приоритет.
    """
    counters = load(root)
    entry = dict(counters.get(name) or {})
    entry["use_count"] = max(0, int(entry.get("use_count", 0) or 0)) + max(0, int(use))
    entry["patch_count"] = max(0, int(entry.get("patch_count", 0) or 0)) + max(0, int(patch))
    if last_used is not None:
        entry["last_used"] = max(0.0, float(last_used))
    elif use:
        entry["last_used"] = time.time()
    else:
        entry.setdefault("last_used", 0.0)
    if candidate_id:
        entry["candidate_id"] = str(candidate_id)
    counters[name] = entry
    save(root, counters)
    return _entry(entry)


def seed(root: Path, name: str, *, candidate_id: Optional[str] = None) -> dict[str, Any]:
    """Завести запись навыка с нулевыми счётчиками (публикация/создание)."""
    return record(root, name, last_used=0.0, candidate_id=candidate_id)


def bump_use(root: Path, name: str) -> dict[str, Any]:
    """Инкремент использования (просмотр навыка)."""
    return record(root, name, use=1)


def bump_patch(root: Path, name: str) -> dict[str, Any]:
    """Инкремент правок (edit/patch навыка)."""
    return record(root, name, patch=1)


def forget(root: Path, name: str) -> bool:
    """Удалить счётчики навыка (после удаления навыка)."""
    counters = load(root)
    if name not in counters:
        return False
    counters.pop(name, None)
    save(root, counters)
    return True

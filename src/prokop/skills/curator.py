"""Куратор навыков (жизненный цикл по метрикам).

Следит только за навыками, созданными агентом (происхождение ``agent``):
встроенные и хаб-навыки неприкосновенны, закреплённые (pinned) освобождены
от авто-переходов. Максимально деструктивное действие — архив
(в ``.archive/``), никогда не удаление.

Устаревание решается по метрикам (``<корень>/.metrics.json``), а mtime —
только fallback для навыков без записи:

* записи нет (legacy) → **не устарел** (ноль архивов у старых навыков);
* ``last_used > 0`` → устарел, если прошло больше 30 дней И ``use_count < 1``
  И ``patch_count == 0``;
* ``last_used == 0`` (запись есть, использования не было) → mtime fallback:
  для «своих» навыков устаревает то, что не менялось 30 дней.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.skills import metrics as metrics_store
from prokop.skills.model import Skill

log = get_logger("skills.curator")

#: Возраст активности, после которого навык считается устаревшим (секунд).
STALE_AFTER_SECONDS = 30 * 24 * 3600

ARCHIVE_DIRNAME = ".archive"


def _entries(metrics: Any) -> dict[str, dict[str, Any]]:
    """Привести метрики к виду ``{имя: запись}`` (плоский или полный store)."""
    if not isinstance(metrics, dict):
        return {}
    skills = metrics.get("skills")
    if isinstance(skills, dict):
        return {str(name): entry for name, entry in skills.items() if isinstance(entry, dict)}
    return {
        str(name): entry
        for name, entry in metrics.items()
        if isinstance(entry, dict)
    }


class Curator:
    """Куратор навыков в корневом каталоге."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.archive_dir = self.root / ARCHIVE_DIRNAME

    # --- правила -------------------------------------------------------

    def _protected(self, skill: Skill) -> bool:
        """Неприкосновенен ли навык для куратора."""
        if skill.provenance != "agent":
            return True
        if skill.pinned:
            return True
        return False

    def is_stale(
        self,
        skill: Skill,
        metrics: Optional[dict[str, dict[str, Any]]] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Устарел ли навык: по метрикам, а mtime — только fallback.

        ``metrics`` — счётчики (плоские или полный файл); если не переданы,
        читаются из ``.metrics.json`` корня. Legacy-навык без записи не
        считается устаревшим: авто-архивации старых профилей нет.
        """
        if self._protected(skill):
            return False
        now = now if now is not None else time.time()
        counters = metrics if metrics is not None else metrics_store.load(self.root)
        entry = _entries(counters).get(skill.name)
        if entry is None:
            return False
        try:
            last_used = float(entry.get("last_used", 0.0) or 0.0)
            use_count = int(entry.get("use_count", 0) or 0)
            patch_count = int(entry.get("patch_count", 0) or 0)
        except (TypeError, ValueError):
            return False
        if last_used > 0:
            return (
                (now - last_used) > STALE_AFTER_SECONDS
                and use_count < 1
                and patch_count == 0
            )
        return self._stale_by_mtime(skill, now)

    def _stale_by_mtime(self, skill: Skill, now: float) -> bool:
        """Fallback для «своих» навыков с записью метрик без использования."""
        skill_file = skill.path / "SKILL.md"
        if not skill_file.exists():
            return False
        return (now - skill_file.stat().st_mtime) > STALE_AFTER_SECONDS

    # --- действия ---------------------------------------------------------

    def archive(
        self,
        skill: Skill,
        metrics: Optional[dict[str, dict[str, Any]]] = None,
    ) -> bool:
        """Архивировать устаревший навык агента (не удалять)."""
        if self._protected(skill):
            log.info("Навык %s защищён от архивации", skill.name)
            return False
        if not self.is_stale(skill, metrics):
            return False
        return self._move_to_archive(skill)

    def _move_to_archive(self, skill: Skill) -> bool:
        """Переместить навык в ``.archive/`` (никогда не удалять).

        Если имя архива занято, используется суффикс ``<name>.<ts>``: прежний
        архив сохраняется, новый не затирает его. Удалять архив нельзя — это
        единственная защита от потери навыка.
        """
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        target = self.archive_dir / skill.path.name
        if target.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
            candidate = self.archive_dir / f"{skill.path.name}.{stamp}"
            counter = 1
            while candidate.exists():
                candidate = self.archive_dir / f"{skill.path.name}.{stamp}.{counter}"
                counter += 1
            log.warning(
                "Архив %s уже существует; навык %s сохранён как %s",
                target.name,
                skill.name,
                candidate.name,
            )
            target = candidate
        shutil.move(str(skill.path), str(target))
        log.info("Навык %s архивирован", skill.name)
        return True

    def delete(self, skill: Skill) -> bool:
        """Удаление навыка; для закреплённых — отклоняется."""
        if skill.pinned:
            log.warning("Удаление закреплённого навыка %s отклонено", skill.name)
            return False
        if skill.path.exists():
            shutil.rmtree(skill.path)
            return True
        return False

    def run(self, skills: list[Skill]) -> list[str]:
        """Прогнать куратора по списку навыков; возвращает архивированные имена."""
        counters = metrics_store.load(self.root)
        now = time.time()
        archived: list[str] = []
        for skill in skills:
            if self._protected(skill):
                continue
            if not self.is_stale(skill, counters, now):
                continue
            if self._move_to_archive(skill):
                archived.append(skill.name)
        return archived

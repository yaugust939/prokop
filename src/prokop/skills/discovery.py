"""Обнаружение навыков.

Локальное обнаружение — сканирование каталогов (встроенные,
пользовательские, проектные) с кэшем по сигнатуре mtime. Навыки
фильтруются по платформе и списку отключённых.
"""

from __future__ import annotations

import platform
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.skills import metrics as metrics_store
from prokop.skills.model import SKILL_FILENAME, Skill, parse_skill_file

log = get_logger("skills.discovery")

#: Время жизни кэша обнаружения, секунд.
CACHE_TTL_SECONDS = 30.0

#: Соответствие имён платформ навыка текущей ОС.
_PLATFORM_ALIASES = {
    "windows": ("windows",),
    "macos": ("darwin",),
    "linux": ("linux",),
}


@dataclass
class SkillStore:
    """Один каталог навыков с меткой происхождения."""

    path: Path
    provenance: str = "user"
    #: Навыки считаются проектными.
    is_project: bool = False


class _CacheEntry:
    def __init__(self, signature: float, skills: list[Skill]) -> None:
        self.signature = signature
        self.skills = skills
        self.created_at = time.monotonic()


def _iter_skill_files(root: Path):
    """Файлы ``SKILL.md`` в видимых каталогах (скрытые не сканируются).

    Архив куратора (``.archive/``) и любые каталоги, начинающиеся с точки,
    исключены: архивный навык не должен снова попадать в список, индекс и
    проверку занятых имён. Иначе повторный ``curate --apply`` «нашёл» бы уже
    перемещённый навык и попытался архивировать его второй раз.
    """
    for skill_file in sorted(Path(root).glob(f"**/{SKILL_FILENAME}")):
        relative = skill_file.relative_to(root)
        if any(part.startswith(".") for part in relative.parts[:-1]):
            continue
        yield skill_file


def _dir_signature(path: Path) -> float:
    """Сигнатура каталога: максимум mtime видимых файлов навыков."""
    latest = 0.0
    for skill_file in _iter_skill_files(path):
        latest = max(latest, skill_file.stat().st_mtime)
    return latest


def _platform_ok(platforms: list[str]) -> bool:
    """Проходит ли навык фильтр платформы."""
    if not platforms:
        return True
    current = platform.system().lower()
    for entry in platforms:
        aliases = _PLATFORM_ALIASES.get(entry.lower(), (entry.lower(),))
        if current in aliases:
            return True
    return False


def discover_skills(
    stores: list[SkillStore],
    *,
    disabled: Optional[list[str]] = None,
    trusted_projects: Optional[set[str]] = None,
    cache: Optional[dict[str, _CacheEntry]] = None,
    metrics: Optional[dict[str, dict[str, Any]]] = None,
) -> list[Skill]:
    """Найти навыки во всех каталогах.

    Ненадёжные проектные навыки (каталог не в ``trusted_projects``)
    пропускаются. Результат кэшируется по сигнатуре каталога.

    ``metrics`` — готовые счётчики (``{имя: запись}``); если не переданы,
    читаются из ``.metrics.json`` каждого каталога. Счётчики подмешиваются
    поверх кэша, поэтому просмотр навыка сразу виден следующему обнаружению.
    """
    disabled_set = set(disabled or [])
    trusted = trusted_projects or set()
    results: list[Skill] = []
    local_cache = cache if cache is not None else {}

    for store in stores:
        if not store.path.exists():
            continue
        if store.is_project and str(store.path) not in trusted:
            log.warning("Проектные навыки %s в карантине: каталог не доверен", store.path)
            continue
        signature = _dir_signature(store.path)
        entry = local_cache.get(str(store.path))
        if entry and entry.signature == signature and (time.monotonic() - entry.created_at) < CACHE_TTL_SECONDS:
            candidates = entry.skills
        else:
            candidates = _scan(store)
            local_cache[str(store.path)] = _CacheEntry(signature, candidates)
        counters = metrics if metrics is not None else metrics_store.load(store.path)
        for skill in candidates:
            if skill.name in disabled_set:
                continue
            if not _platform_ok(skill.meta.platforms):
                continue
            results.append(_with_counters(skill, counters))
    return results


def _with_counters(skill: Skill, counters: Optional[dict[str, dict[str, Any]]]) -> Skill:
    """Наложить счётчики ``.metrics.json`` на обнаруженный навык."""
    entry = (counters or {}).get(skill.name)
    if not isinstance(entry, dict):
        return skill
    try:
        use_count = max(0, int(entry.get("use_count", 0) or 0))
        patch_count = max(0, int(entry.get("patch_count", 0) or 0))
        last_used = max(0.0, float(entry.get("last_used", 0.0) or 0.0))
    except (TypeError, ValueError):
        return skill
    return replace(
        skill,
        use_count=use_count,
        view_count=use_count,
        patch_count=patch_count,
        last_used=last_used,
    )


def _provenance(meta: Any, store: SkillStore) -> tuple[str, bool]:
    """Происхождение и закрепление из ``metadata.prokop`` (иначе — из каталога).

    ``origin`` — ключ, который пишет публикация кандидата (``origin: agent``);
    ``provenance`` — явный ключ для остальных источников. Оба равнозначны.
    """
    block = meta.metadata.get("prokop") if isinstance(meta.metadata, dict) else None
    if not isinstance(block, dict):
        return store.provenance, False
    provenance = str(block.get("provenance") or block.get("origin") or store.provenance)
    return provenance, bool(block.get("pinned", False))


def _scan(store: SkillStore) -> list[Skill]:
    """Просканировать один каталог навыков (скрытые подкаталоги пропускаются)."""
    skills: list[Skill] = []
    for skill_file in _iter_skill_files(store.path):
        try:
            text = skill_file.read_text(encoding="utf-8")
            meta, _body = parse_skill_file(text)
        except Exception as exc:  # noqa: BLE001 — битый навык пропускается
            log.warning("Навык %s пропущен: %s", skill_file, exc)
            continue
        category = skill_file.parent.parent.name if skill_file.parent != store.path else ""
        provenance, pinned = _provenance(meta, store)
        skills.append(
            Skill(
                meta=meta,
                path=skill_file.parent,
                category=category,
                provenance=provenance,
                pinned=pinned,
            )
        )
    return skills

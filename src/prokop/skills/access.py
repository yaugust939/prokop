"""Инструменты доступа к навыкам (прогрессивное раскрытие).

Перечисление — только метаданные (экономно по токенам); просмотр — полный
текст ``SKILL.md`` или связанного файла; управление — создание,
редактирование, патч, удаление и запись/удаление связанных файлов.

Имя навыка и категория приходят из аргументов модели, поэтому валидируются
до сборки пути: только буквы/цифры/``_``/``-`` (без слэшей, ``..``, ``:``,
``*``, ``.``), а итоговый путь проверяется на вложенность в корень навыков.
"""

from __future__ import annotations

import json
import re
import shutil
import unicodedata
from pathlib import Path
from typing import Any, Optional

import yaml

from prokop.logging_setup import get_logger
from prokop.skills import metrics as metrics_store
from prokop.skills.discovery import SkillStore, discover_skills
from prokop.skills.model import (
    SKILL_FILENAME,
    SkillError,
    parse_skill_file,
    validate_related_path,
)

log = get_logger("skills.access")

MANAGE_ACTIONS = ("create", "edit", "patch", "delete", "write_file", "remove_file")

#: Допустимое имя навыка/категории: без разделителей пути и спецсимволов.
_NAME_RE = re.compile(r"^[\w-]{1,64}$", re.UNICODE)

#: Зарезервированные имена устройств Windows: каталог с таким именем недоступен.
DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
    # Надстрочные варианты: NFKC обычно сводит их к цифрам, но проверяем и так.
    | {f"COM{superscript}" for superscript in "¹²³"}
    | {f"LPT{superscript}" for superscript in "¹²³"}
)


def _validate_slug(value: Any, prefix: str) -> str:
    """Слаг без разделителей пути и без имён устройств Windows.

    Имя нормализуется по NFKC до проверки: полноширинные и надстрочные формы
    (``ＣＯＮ``, ``COM¹``) не должны обходить denylist, а ответ возвращает
    уже нормализованное имя.
    """
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not _NAME_RE.match(text):
        raise SkillError(
            f"{prefix}: {value!r} — разрешены буквы, цифры, «_» и «-», "
            "до 64 символов, без разделителей пути"
        )
    if text.upper() in DEVICE_NAMES:
        raise SkillError(
            f"{prefix}: {value!r} — зарезервированное имя устройства Windows"
        )
    return text


def validate_name(value: Any) -> str:
    """Проверить имя навыка: слаг без разделителей пути (``SkillError`` иначе)."""
    return _validate_slug(value, "Недопустимое имя навыка")


def validate_category(value: Any) -> Optional[str]:
    """Проверить категорию (``None``/пусто — без категории)."""
    if value is None:
        return None
    if not str(value).strip():
        return None
    return _validate_slug(value, "Недопустимая категория")


def ensure_inside(root: Path, target: Path) -> Path:
    """Гарантировать, что ``target`` лежит внутри ``root`` (иначе ``SkillError``)."""
    root_resolved = Path(root).resolve()
    target_resolved = Path(target).resolve()
    if target_resolved != root_resolved and root_resolved not in target_resolved.parents:
        raise SkillError(f"Путь вне корня навыков: {target}")
    return Path(target)


def _touch_metrics(root: Path, name: str, *, action: str) -> None:
    """Учесть мутацию навыка в ``.metrics.json``; сбой метрик не отменяет операцию."""
    try:
        if action == "create":
            metrics_store.seed(root, name)
        else:
            metrics_store.bump_patch(root, name)
    except Exception as exc:  # noqa: BLE001 — доступ важнее счётчиков
        log.warning("Метрики навыка %s не обновлены: %s", name, exc)


def _mark_agent_origin(content: str) -> str:
    """Проставить ``metadata.prokop.origin: agent`` в ``SKILL.md``.

    Навык, созданный или переписанный инструментом ``skill_manage``, — всегда
    агентский: без этого признака куратор считал бы его чужим и никогда не
    переводил в архив по метрикам. Остальные поля frontmatter (включая
    ``tags`` и явный ``pinned``) сохраняются.
    """
    if not content.startswith("---"):
        return content
    parts = content.split("---", 2)
    if len(parts) < 3:
        return content
    try:
        data = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return content
    if not isinstance(data, dict):
        return content
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    prokop = metadata.get("prokop")
    if not isinstance(prokop, dict):
        prokop = {}
    prokop["origin"] = "agent"
    metadata["prokop"] = prokop
    data["metadata"] = metadata
    dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    return f"---\n{dumped}---{parts[2]}"


class SkillsAccess:
    """Доступ к навыкам внутри корневого каталога."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # --- перечисление ---------------------------------------------------

    def list_skills(self, category: Optional[str] = None) -> str:
        """Метаданные всех навыков (tier-1, без полного текста)."""
        skills = discover_skills([SkillStore(self.root, provenance="user")])
        if category:
            skills = [s for s in skills if s.category == category]
        payload = [
            {
                "name": s.name,
                "description": s.meta.description,
                "category": s.category,
                "tags": (s.meta.metadata.get("prokop", {}) or {}).get("tags", [])
                if isinstance(s.meta.metadata.get("prokop"), dict)
                else [],
                "has_files": any(p.name in ("references", "templates", "scripts", "assets") and p.is_dir() for p in s.path.iterdir()),
            }
            for s in skills
        ]
        return json.dumps(payload, ensure_ascii=False)

    # --- просмотр ---------------------------------------------------------

    def view(self, name: str, file_path: Optional[str] = None) -> str:
        """Полный текст навыка или конкретного связанного файла."""
        skill_dir = self._find_dir(name)
        if file_path:
            target = validate_related_path(skill_dir, file_path)
            if not target.exists():
                raise SkillError(f"Файл не найден: {file_path}")
            return target.read_text(encoding="utf-8")
        return (skill_dir / SKILL_FILENAME).read_text(encoding="utf-8")

    # --- управление --------------------------------------------------------

    def manage(
        self,
        action: str,
        name: str,
        *,
        content: Optional[str] = None,
        category: Optional[str] = None,
        file_path: Optional[str] = None,
        file_content: Optional[str] = None,
        old_string: Optional[str] = None,
        new_string: Optional[str] = None,
        replace_all: bool = False,
    ) -> str:
        """Выполнить операцию управления навыком.

        Имя нормализуется один раз: в путь и в ответ попадает ``safe_name``,
        а не сырая строка с пробелами/переводами строк.
        """
        if action not in MANAGE_ACTIONS:
            raise SkillError(f"Неизвестное действие: {action}")
        safe_name = validate_name(name)
        if action == "create":
            return self._create(safe_name, content or "", category)
        if action == "edit":
            return self._edit(safe_name, content or "")
        if action == "patch":
            return self._patch(safe_name, old_string or "", new_string or "", replace_all)
        if action == "delete":
            return self._delete(safe_name)
        if action == "write_file":
            return self._write_file(safe_name, file_path or "", file_content or "")
        if action == "remove_file":
            return self._remove_file(safe_name, file_path or "")

    # --- реализация операций ------------------------------------------------

    def _dir_for(self, name: str, category: Optional[str]) -> Path:
        """Каталог навыка: имя и категория валидированы, путь внутри корня."""
        safe_name = validate_name(name)
        safe_category = validate_category(category)
        base = self.root
        if safe_category is not None:
            base = ensure_inside(self.root, self.root / safe_category)
        return ensure_inside(self.root, base / safe_name)

    def _find_dir(self, name: str) -> Path:
        """Найти каталог навыка по имени, не выходя за пределы корня.

        Скрытые каталоги (``.archive/`` и прочие) не просматриваются: архивный
        навык нельзя случайно открыть, изменить или удалить по имени.
        """
        safe_name = validate_name(name)
        root_resolved = self.root.resolve()
        for candidate in self.root.glob(f"**/{safe_name}/{SKILL_FILENAME}"):
            resolved = candidate.resolve()
            if root_resolved not in resolved.parents:
                continue
            relative = resolved.parent.relative_to(root_resolved)
            if any(part.startswith(".") for part in relative.parts[:-1]):
                continue
            return candidate.parent
        raise SkillError(f"Навык не найден: {name}")

    def _create(self, name: str, content: str, category: Optional[str]) -> str:
        content = _mark_agent_origin(content)
        parse_skill_file(content)  # валидация метаданных
        target = self._dir_for(name, category)
        if target.exists():
            raise SkillError(f"Навык уже существует: {name}")
        target.mkdir(parents=True, exist_ok=True)
        (target / SKILL_FILENAME).write_text(content, encoding="utf-8")
        _touch_metrics(self.root, name, action="create")
        return json.dumps({"ok": True, "created": name}, ensure_ascii=False)

    def _edit(self, name: str, content: str) -> str:
        content = _mark_agent_origin(content)
        parse_skill_file(content)
        target = self._find_dir(name)
        (target / SKILL_FILENAME).write_text(content, encoding="utf-8")
        _touch_metrics(self.root, name, action="patch")
        return json.dumps({"ok": True, "edited": name}, ensure_ascii=False)

    def _patch(self, name: str, old_string: str, new_string: str, replace_all: bool) -> str:
        if not old_string:
            raise SkillError("Патч требует old_string")
        target = self._find_dir(name) / SKILL_FILENAME
        text = target.read_text(encoding="utf-8")
        if old_string not in text:
            raise SkillError("old_string не найден в навыке")
        if not replace_all and text.count(old_string) > 1:
            raise SkillError("old_string встречается более одного раза; уточните контекст или включите replace_all")
        patched = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
        target.write_text(patched, encoding="utf-8")
        _touch_metrics(self.root, name, action="patch")
        return json.dumps({"ok": True, "patched": name}, ensure_ascii=False)

    def _delete(self, name: str) -> str:
        target = self._find_dir(name)
        shutil.rmtree(target)
        try:
            metrics_store.forget(self.root, name)
        except Exception as exc:  # noqa: BLE001 — метрики не мешают удалению
            log.warning("Метрики навыка %s не удалены: %s", name, exc)
        return json.dumps({"ok": True, "deleted": name}, ensure_ascii=False)

    def _write_file(self, name: str, file_path: str, file_content: str) -> str:
        skill_dir = self._find_dir(name)
        target = validate_related_path(skill_dir, file_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file_content, encoding="utf-8")
        return json.dumps({"ok": True, "wrote": file_path}, ensure_ascii=False)

    def _remove_file(self, name: str, file_path: str) -> str:
        skill_dir = self._find_dir(name)
        target = validate_related_path(skill_dir, file_path)
        if not target.exists():
            raise SkillError(f"Файл не найден: {file_path}")
        target.unlink()
        return json.dumps({"ok": True, "removed": file_path}, ensure_ascii=False)

"""Инструменты доступа к навыкам (набор `skills`).

Три инструмента ядра поверх :class:`~prokop.skills.access.SkillsAccess`:

- ``skills_list`` — метаданные навыков профиля (tier-1, без полного текста);
- ``skill_view`` — полный текст ``SKILL.md`` или связанного файла;
- ``skill_manage`` — создание, редактирование, патч, удаление навыка и
  запись/удаление связанных файлов.

Регистрация — на импорте модуля (пакетный шаблон ядра, см.
:mod:`prokop.tools.registry`). Корень навыков резолвится через домашний
каталог профиля (:mod:`prokop.home` / :mod:`prokop.paths`), а не жёстким
путём. Любая ошибка доступа возвращается JSON-строкой с полем ``error``:
исключение не должно выходить в цикл хода.
"""

from __future__ import annotations

import json
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Optional

from prokop.logging_setup import get_logger
from prokop.skills import metrics as metrics_store
from prokop.skills.access import MANAGE_ACTIONS, SkillsAccess, validate_name
from prokop.tools.registry import ToolRegistry, get_registry, register

log = get_logger("skills.tools")

#: Имя набора инструментов.
TOOLSET = "skills"

#: Имя каталога пользовательских навыков внутри профиля.
SKILLS_DIR = "skills"

#: Корень навыков текущего хода (ставит CLI-слой через :func:`set_skills_root`).
_ROOT_OVERRIDE: ContextVar[Optional[Path]] = ContextVar("prokop_skills_root", default=None)

#: Имена инструментов.
LIST_TOOL = "skills_list"
VIEW_TOOL = "skill_view"
MANAGE_TOOL = "skill_manage"

LIST_SCHEMA: dict[str, Any] = {
    "description": (
        "Перечислить навыки профиля: имя, описание, категория, теги и наличие "
        "связанных файлов. Полный текст навыка не возвращается — для него "
        "используйте skill_view."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "description": "Фильтр по категории навыка",
            },
        },
    },
}

VIEW_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать полный текст навыка (SKILL.md) или связанного файла внутри "
        "разрешённых подкаталогов references/templates/scripts/assets."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Имя навыка"},
            "file_path": {
                "type": "string",
                "description": "Путь связанного файла внутри каталога навыка",
            },
        },
        "required": ["name"],
    },
}

MANAGE_SCHEMA: dict[str, Any] = {
    "description": (
        "Управление навыками: create — создать навык из полного текста SKILL.md, "
        "edit — перезаписать SKILL.md, patch — точечная замена old_string → "
        "new_string, delete — удалить навык, write_file/remove_file — записать "
        "или удалить связанный файл."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(MANAGE_ACTIONS),
                "description": "Действие",
            },
            "name": {"type": "string", "description": "Имя навыка"},
            "content": {
                "type": "string",
                "description": "Полный текст SKILL.md (для create/edit)",
            },
            "category": {
                "type": "string",
                "description": "Категория (для create)",
            },
            "file_path": {
                "type": "string",
                "description": "Путь связанного файла (для write_file/remove_file)",
            },
            "file_content": {
                "type": "string",
                "description": "Содержимое связанного файла (для write_file)",
            },
            "old_string": {
                "type": "string",
                "description": "Что заменить (для patch)",
            },
            "new_string": {
                "type": "string",
                "description": "На что заменить (для patch)",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Заменить все вхождения (для patch)",
            },
        },
        "required": ["action", "name"],
    },
}


def skills_root() -> Path:
    """Корень навыков профиля (резолверы ядра, без жёстких путей).

    Приоритет: корень, привязанный к текущему ходу (``ctx.home`` из CLI),
    затем домашний каталог профиля, затем резолвер ``prokop.paths``.
    """
    override = _ROOT_OVERRIDE.get()
    if override is not None:
        return Path(override)

    from prokop import paths
    from prokop.home import home_dir

    try:
        base = home_dir()
    except Exception:  # noqa: BLE001 — окружение профиля может быть недоступно
        base = paths.resolve_home()
    return Path(base) / SKILLS_DIR


def set_skills_root(root: Path) -> Token:
    """Привязать корень навыков к контексту (вызывается CLI-слоем на ход)."""
    return _ROOT_OVERRIDE.set(Path(root))


def reset_skills_root(token: Token) -> None:
    """Вернуть прежний корень навыков."""
    _ROOT_OVERRIDE.reset(token)


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать инструменты набора `skills` (идемпотентно).

    Явная функция нужна сборке хода: модуль мог быть импортирован раньше, а
    реестр — пересоздан, поэтому одной регистрации на импорте недостаточно.
    """
    reg = registry or get_registry()
    for name, schema, handler in (
        (LIST_TOOL, LIST_SCHEMA, handle_skills_list),
        (VIEW_TOOL, VIEW_SCHEMA, handle_skill_view),
        (MANAGE_TOOL, MANAGE_SCHEMA, handle_skill_manage),
    ):
        if reg.get(name) is None:
            register(name, TOOLSET, schema, handler, check_fn=_available, registry=reg)


def _access() -> SkillsAccess:
    return SkillsAccess(skills_root())


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _available() -> bool:
    """Доступность набора: корень навыков резолвится."""
    try:
        skills_root()
    except Exception:  # noqa: BLE001 — недоступность не должна ронять реестр
        return False
    return True


def handle_skills_list(category: Optional[str] = None, **_: Any) -> str:
    """Перечислить навыки профиля (метаданные, tier-1)."""
    try:
        return _access().list_skills(category)
    except Exception as exc:  # noqa: BLE001 — ошибка доступа не роняет ход
        log.warning("skills_list завершился ошибкой: %s", exc)
        return _error(str(exc))


def handle_skill_view(
    name: str,
    file_path: Optional[str] = None,
    **_: Any,
) -> str:
    """Показать полный текст навыка или связанного файла.

    Просмотр — единственное место, где растёт ``use_count`` и ``last_used``:
    ``skills_list`` счётчики не трогает (иначе листинг «оживлял» бы всё).
    """
    try:
        safe_name = validate_name(name)
        text = _access().view(safe_name, file_path)
    except Exception as exc:  # noqa: BLE001 — SkillError и path traversal → JSON
        log.warning("skill_view завершился ошибкой: %s", exc)
        return _error(str(exc))
    try:
        metrics_store.bump_use(skills_root(), safe_name)
    except Exception as exc:  # noqa: BLE001 — метрики не отменяют просмотр
        log.warning("Метрики просмотра %s не обновлены: %s", safe_name, exc)
    return json.dumps(
        {"name": safe_name, "file_path": file_path, "content": text}, ensure_ascii=False
    )


def handle_skill_manage(
    action: str,
    name: str,
    content: Optional[str] = None,
    category: Optional[str] = None,
    file_path: Optional[str] = None,
    file_content: Optional[str] = None,
    old_string: Optional[str] = None,
    new_string: Optional[str] = None,
    replace_all: bool = False,
    **_: Any,
) -> str:
    """Выполнить операцию управления навыком."""
    try:
        return _access().manage(
            str(action),
            str(name),
            content=content,
            category=category,
            file_path=file_path,
            file_content=file_content,
            old_string=old_string,
            new_string=new_string,
            replace_all=bool(replace_all),
        )
    except Exception as exc:  # noqa: BLE001 — ошибка доступа не роняет ход
        log.warning("skill_manage завершился ошибкой: %s", exc)
        return _error(str(exc))


register_tools()

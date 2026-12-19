"""Единый резолвер домашнего каталога профиля.

Весь код, читающий или пишущий состояние, резолвит пути через этот модуль,
а не использует жёсткие пути. Поддерживаются множественные изолированные
профили с собственным домашним каталогом.

Имя профиля — один безопасный сегмент каталога: буквы/цифры/``_``/``-``/``.``,
без разделителей пути, ``..`` и зарезервированных имён Windows. Так ``PROKOP_PROFILE``
не может вывести состояние за пределы корня профилей.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

ENV_HOME = "PROKOP_HOME"
ENV_PROFILE = "PROKOP_PROFILE"
DEFAULT_ROOT_NAME = ".prokop"
DEFAULT_PROFILE = "default"

#: Допустимое имя профиля: один сегмент, до 64 символов.
_PROFILE_NAME_RE = re.compile(r"^\w[\w.-]{0,63}$")

#: Зарезервированные имена устройств Windows (``CON``, ``NUL``, ``COM1``…).
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class InvalidProfileError(ValueError):
    """Имя профиля не является безопасным сегментом каталога."""


def validate_profile_name(name: object) -> str:
    """Проверить имя профиля и вернуть его без изменений.

    Допустимы только имена из букв (включая кириллицу), цифр, ``_``, ``-`` и
    ``.``, начинающиеся с буквы/цифры/``_``. Разделители пути, ``.``/``..``,
    NUL, пробелы и имена устройств Windows отклоняются.
    """
    if not isinstance(name, str) or not name:
        raise InvalidProfileError("недопустимое имя профиля: пустое значение")
    base = name.split(".", 1)[0].upper()
    if (
        not _PROFILE_NAME_RE.fullmatch(name)
        or name in (".", "..")
        or name.endswith(".")
        or base in _WINDOWS_RESERVED
    ):
        raise InvalidProfileError(
            "недопустимое имя профиля: нужен один сегмент из букв, цифр, "
            "«_», «-», «.» до 64 символов"
        )
    return name


@lru_cache(maxsize=None)
def _root() -> Path:
    """Корневой каталог профилей (кэшируется)."""
    root = os.environ.get(ENV_HOME)
    if root:
        return Path(root).expanduser().resolve()
    return Path.home() / DEFAULT_ROOT_NAME


def root_dir() -> Path:
    """Корневой каталог всех профилей."""
    return _root()


def profile_name() -> str:
    """Имя активного профиля (из окружения, иначе ``default``)."""
    raw = os.environ.get(ENV_PROFILE)
    if not raw:
        return DEFAULT_PROFILE
    return validate_profile_name(raw)


def home_dir() -> Path:
    """Домашний каталог активного профиля (создаётся при отсутствии)."""
    path = _root() / validate_profile_name(profile_name())
    path.mkdir(parents=True, exist_ok=True)
    return path


def resolve(*parts: str) -> Path:
    """Разрешить путь относительно домашнего каталога профиля.

    Выход за пределы домашнего каталога профиля (``..``, абсолютный сегмент)
    отклоняется.
    """
    base = home_dir()
    target = base.joinpath(*parts)
    try:
        resolved_base = base.resolve()
        resolved = target.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("не удалось разрешить путь профиля") from exc
    if resolved != resolved_base and resolved_base not in resolved.parents:
        raise ValueError("путь вне домашнего каталога профиля")
    return target


def is_foreign_profile_path(path: object) -> bool:
    """Указывает ли путь внутрь каталога другого профиля текущего корня.

    Служит жёсткой границей изоляции: профиль не может читать/писать
    ``state.db``, память, вложения или подтверждения соседнего профиля.
    Пути вне корня (рабочее пространство) не считаются чужими. При ошибке
    разрешения пути возвращается ``True`` (fail-closed).
    """
    try:
        current = validate_profile_name(profile_name())
        root = _root().resolve()
        target = Path(str(path)).expanduser().resolve()
    except (OSError, RuntimeError, ValueError, InvalidProfileError):
        return True
    try:
        relative = target.relative_to(root)
    except ValueError:
        return False
    if not relative.parts:
        return False
    first = relative.parts[0]
    if os.path.normcase(first) == os.path.normcase(current):
        return False
    if len(relative.parts) > 1:
        return True
    candidate = root / first
    try:
        # Односегментный путь под корнем — каталог/имя другого профиля
        # (в том числе ещё не созданный); исключение — существующий
        # корневой файл вроде общего tasks.md.
        return not (candidate.exists() and candidate.is_file())
    except OSError:
        return True


def reset_cache() -> None:
    """Сбросить кэш корня (переключение профиля в тестах)."""
    _root.cache_clear()

"""Инструмент ``send_file`` (набор ``chat``): отправить файл в текущий чат.

Работает только в контексте события чата: рантайм гейтвея привязывает
адаптер и ``chat_id`` через :mod:`prokop.gateway.chat_scope`. Вне чата
(обычный ход, CLI) возвращает ``{"error": "send_file доступен только в чате"}``.

Контракт ответа — JSON-строка:

- успех: ``{"ok": true, "path": "<абс. путь>", "chat_id": "...", "platform": "..."}``;
- ошибка: ``{"error": "..."}`` (исключения наружу не выходят).

Ограничения безопасности: путь только внутри рабочей области
(``workspace_root()``), без ``..`` и NUL; файл существует и является обычным
файлом; секретные имена не отправляются; размер не больше 50 МБ; подпись не
длиннее 1024 символов. Логи не содержат содержимое файла и секреты.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, Optional

from prokop.gateway.chat_scope import current_chat_delivery
from prokop.logging_setup import get_logger
from prokop.security.redact import mask_text
from prokop.tools.command import workspace_root
from prokop.tools.registry import ToolRegistry, get_registry, register

log = get_logger("tools.chat_file")

#: Имя набора инструментов.
TOOLSET = "chat"

#: Имя инструмента.
TOOL_NAME = "send_file"

#: Потолок размера файла (байты): общий безопасный предел отправки.
MAX_FILE_BYTES = 50 * 1024 * 1024

#: Максимальная длина подписи (символы).
CAPTION_MAX_LENGTH = 1024

#: Лимит результата инструмента (символы).
RESULT_LIMIT = 4000

#: Имена файлов, которые не отправляются (секреты и ключи).
SECRET_NAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_ed25519",
        "auth.json",
        "credentials",
        "kubeconfig",
    }
)

#: Маркеры в имени файла, которые считаются секретом.
SECRET_MARKERS = ("secret", "password", "passwd")

SEND_FILE_SCHEMA: dict[str, Any] = {
    "description": (
        "Отправить файл (PDF, документ, изображение) в текущий чат события. "
        "Доступен только в чате; путь — внутри рабочей области; секретные "
        "файлы не отправляются; размер до 50 МБ."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Путь к существующему файлу внутри рабочей области "
                    "(относительный — от корня рабочего пространства)."
                ),
            },
            "caption": {
                "type": "string",
                "maxLength": CAPTION_MAX_LENGTH,
                "default": "",
                "description": (
                    f"Подпись к файлу (до {CAPTION_MAX_LENGTH} символов)."
                ),
            },
        },
        "required": ["path"],
    },
}


class ChatFileError(Exception):
    """Файл не прошёл локальные ограничения отправки."""


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _is_secret_name(name: str) -> bool:
    lower = (name or "").lower()
    if not lower:
        return False
    if lower in SECRET_NAMES or lower.startswith(".env."):
        return True
    if lower.startswith(("id_rsa.", "id_ed25519.")):
        return True
    return any(marker in lower for marker in SECRET_MARKERS)


def resolve_file(path: Any) -> Path:
    """Проверить путь и вернуть абсолютный путь файла внутри рабочей области."""
    if not isinstance(path, str):
        raise ChatFileError("path должен быть строкой")
    text = path.strip()
    if not text:
        raise ChatFileError("path не задан")
    if "\x00" in text:
        raise ChatFileError("путь вне рабочей области: NUL в пути")
    if ".." in Path(text).parts:
        raise ChatFileError("путь вне рабочей области: «..» запрещён")

    root = workspace_root()
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError) as exc:
        raise ChatFileError("путь вне рабочей области") from exc
    if resolved != root and root not in resolved.parents:
        raise ChatFileError("путь вне рабочей области")
    from prokop.home import is_foreign_profile_path

    if is_foreign_profile_path(resolved):
        raise ChatFileError("файл другого профиля недоступен")
    if not resolved.exists():
        raise ChatFileError("файл не найден")
    if not resolved.is_file():
        raise ChatFileError("путь не является обычным файлом")
    if _is_secret_name(resolved.name):
        raise ChatFileError("секретный файл не отправляется")
    return resolved


async def handle_send_file(
    path: str = "",
    caption: str = "",
    **_extra: Any,
) -> str:
    """Обработчик ``send_file``: отправить файл в текущий чат события."""
    delivery = current_chat_delivery()
    if delivery is None or delivery.adapter is None:
        return _error("send_file доступен только в чате")
    if caption is None:
        caption = ""
    if not isinstance(caption, str):
        return _error("caption должен быть строкой")
    if len(caption) > CAPTION_MAX_LENGTH:
        return _error(f"подпись длиннее {CAPTION_MAX_LENGTH} символов")

    try:
        resolved = resolve_file(path)
    except ChatFileError as exc:
        return _error(str(exc))
    except Exception as exc:  # noqa: BLE001 — ошибка пути не выходит наружу
        log.warning("send_file: ошибка проверки пути (%s)", type(exc).__name__)
        return _error("не удалось проверить путь")

    try:
        size = resolved.stat().st_size
    except OSError:
        return _error("файл недоступен")
    if size > MAX_FILE_BYTES:
        return _error("файл больше 50 МБ (лимит отправки)")

    adapter = delivery.adapter
    try:
        maybe = adapter.send_media(delivery.chat_id, str(resolved), caption=caption)
        result = await maybe if inspect.isawaitable(maybe) else maybe
    except Exception as exc:  # noqa: BLE001 — сбой адаптера не поднимаем наружу
        log.warning(
            "send_file: отправка не удалась (platform=%s, error=%s)",
            delivery.platform,
            type(exc).__name__,
        )
        return _error("не удалось отправить файл")

    if result is None:
        return _error("платформа не поддерживает отправку файлов")
    if not getattr(result, "ok", False):
        category = getattr(result, "error", None)
        category_name = str(getattr(category, "value", category) or "")
        detail = getattr(result, "detail", None)
        log.warning(
            "send_file: платформа отклонила файл (platform=%s, category=%s)",
            delivery.platform,
            category_name or "unknown",
        )
        if category_name == "unsupported":
            return _error("платформа не поддерживает отправку файлов")
        suffix = f": {mask_text(str(detail))}" if detail else ""
        return _error(f"не удалось отправить файл ({category_name or 'ошибка'}){suffix}")

    platform = delivery.platform or str(getattr(adapter, "platform", "") or "")
    log.info(
        "send_file: файл отправлен (platform=%s, chat_id=%s, bytes=%d)",
        platform,
        delivery.chat_id,
        size,
    )
    return json.dumps(
        {
            "ok": True,
            "path": str(resolved),
            "chat_id": delivery.chat_id,
            "platform": platform,
        },
        ensure_ascii=False,
    )


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать ``send_file`` в реестре (идемпотентно)."""
    reg = registry or get_registry()
    if reg.get(TOOL_NAME) is not None:
        return
    register(
        TOOL_NAME,
        TOOLSET,
        SEND_FILE_SCHEMA,
        handle_send_file,
        result_limit=RESULT_LIMIT,
        registry=reg,
    )


register_tools()

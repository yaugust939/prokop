"""Инструменты набора ``mail`` (9 инструментов) для модели.

Инструменты: ``mail_accounts``, ``mail_folders``, ``mail_list``,
``mail_search``, ``mail_read``, ``mail_attachments``, ``mail_flag``,
``mail_move``, ``mail_send``. Схемы — объекты без массивов в ``type``
(GigaChat-совместимость); обработчики ``async``, блокирующая работа —
в ``asyncio.to_thread``; любая ошибка → JSON ``{"error": "<имя>: ..."}``
без исключений наружу и без секретов. Регистрация идемпотентна и
выполняется на импорте. Зависимости для тестов подменяются
``configure_mail_tools``/``reset_mail_tools``.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Optional

from prokop.config import ConfigError
from prokop.logging_setup import get_logger
from prokop.mail.config import (
    MailConfig,
    MailError,
    MailUsageError,
    mail_config_from_dict,
    mail_creds_path,
)
from prokop.mail.imap import normalize_uid
from prokop.mail.message import validate_header_value
from prokop.mail.service import MailService
from prokop.security.redact import mask_text
from prokop.tools.registry import ToolRegistry, get_registry, register

log = get_logger("mail.tools")

#: Имя набора инструментов.
TOOLSET = "mail"

#: Имена инструментов.
MAIL_ACCOUNTS = "mail_accounts"
MAIL_FOLDERS = "mail_folders"
MAIL_LIST = "mail_list"
MAIL_SEARCH = "mail_search"
MAIL_READ = "mail_read"
MAIL_ATTACHMENTS = "mail_attachments"
MAIL_FLAG = "mail_flag"
MAIL_MOVE = "mail_move"
MAIL_SEND = "mail_send"

#: Лимиты аргументов.
LIST_LIMIT_MIN = 1
LIST_LIMIT_MAX = 100
SEARCH_LIMIT_MIN = 1
SEARCH_LIMIT_MAX = 200
MAX_CHARS_MIN = 500
MAX_CHARS_MAX = 100_000
SUBJECT_MAX_LENGTH = 500
TEXT_MAX_LENGTH = 50_000

#: Варианты флага.
FLAG_VALUES = ("seen", "unseen", "flagged", "unflagged")

#: Лимиты результата инструментов (символы).
RESULT_LIMIT_ACCOUNTS = 20_000
RESULT_LIMIT_FOLDERS = 50_000
RESULT_LIMIT_LIST = 100_000
RESULT_LIMIT_SEARCH = 100_000
RESULT_LIMIT_READ = 250_000
RESULT_LIMIT_ATTACHMENTS = 20_000
RESULT_LIMIT_SHORT = 4_000

_UID_PROPERTY = {
    "type": "string",
    "pattern": r"^\d+$",
    "description": "Числовой UID письма (только цифры).",
}
_ACCOUNT_PROPERTY = {
    "type": "string",
    "description": "Имя аккаунта из mail.json (по умолчанию — default).",
}
_FOLDER_PROPERTY = {
    "type": "string",
    "default": "INBOX",
    "description": "Папка IMAP (по умолчанию INBOX).",
}

MAIL_ACCOUNTS_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать почтовые аккаунты из mail.json: логин, серверы, порты, "
        "default и allow_write. Без сети и без паролей. Требует "
        "mail.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {"account": _ACCOUNT_PROPERTY},
        "required": [],
    },
}

MAIL_FOLDERS_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать папки IMAP-аккаунта. Чтение, \\Seen не ставится. "
        "Требует mail.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {"account": _ACCOUNT_PROPERTY},
        "required": [],
    },
}

MAIL_LIST_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать последние письма папки (новые первыми): uid, дата, от, "
        "кому, тема, флаги, размер. Чтение без \\Seen. Требует "
        "mail.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "account": _ACCOUNT_PROPERTY,
            "folder": _FOLDER_PROPERTY,
            "limit": {
                "type": "integer",
                "minimum": LIST_LIMIT_MIN,
                "maximum": LIST_LIMIT_MAX,
                "description": "Сколько писем вернуть (1..100, по умолчанию mail.max_list).",
            },
            "unread_only": {
                "type": "boolean",
                "default": False,
                "description": "Только непрочитанные письма.",
            },
        },
        "required": [],
    },
}

MAIL_SEARCH_SCHEMA: dict[str, Any] = {
    "description": (
        "Найти письма в папке по критериям (от, кому, тема, текст, даты, "
        "непрочитанные, с флагом). Чтение без \\Seen. Требует "
        "mail.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "account": _ACCOUNT_PROPERTY,
            "folder": _FOLDER_PROPERTY,
            "text": {
                "type": "string",
                "description": "Подстрока в теле/заголовках письма.",
            },
            "from": {"type": "string", "description": "Отправитель (подстрока)."},
            "to": {"type": "string", "description": "Получатель (подстрока)."},
            "subject": {"type": "string", "description": "Тема (подстрока)."},
            "since": {
                "type": "string",
                "description": "Дата YYYY-MM-DD: письма начиная с этой даты.",
            },
            "before": {
                "type": "string",
                "description": "Дата YYYY-MM-DD: письма раньше этой даты.",
            },
            "unread": {
                "type": "boolean",
                "default": False,
                "description": "Только непрочитанные письма.",
            },
            "flagged": {
                "type": "boolean",
                "default": False,
                "description": "Только письма с флагом.",
            },
            "limit": {
                "type": "integer",
                "minimum": SEARCH_LIMIT_MIN,
                "maximum": SEARCH_LIMIT_MAX,
                "description": "Сколько результатов вернуть (1..200).",
            },
        },
        "required": [],
    },
}

MAIL_READ_SCHEMA: dict[str, Any] = {
    "description": (
        "Прочитать письмо по uid: заголовки, список вложений и текст. "
        "Чтение без \\Seen. Требует mail.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "uid": _UID_PROPERTY,
            "folder": _FOLDER_PROPERTY,
            "max_chars": {
                "type": "integer",
                "minimum": MAX_CHARS_MIN,
                "maximum": MAX_CHARS_MAX,
                "description": "Максимум символов текста (500..100000).",
            },
            "account": _ACCOUNT_PROPERTY,
        },
        "required": ["uid"],
    },
}

MAIL_ATTACHMENTS_SCHEMA: dict[str, Any] = {
    "description": (
        "Сохранить вложения письма в каталог внутри рабочей области. "
        "Существующие файлы не перезаписываются; лимиты mail.max_attachments "
        "и mail.max_attachment_bytes. Требует mail.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "uid": _UID_PROPERTY,
            "folder": _FOLDER_PROPERTY,
            "dest": {
                "type": "string",
                "minLength": 1,
                "description": "Каталог внутри рабочей области (относительный — от корня).",
            },
            "account": _ACCOUNT_PROPERTY,
        },
        "required": ["uid", "dest"],
    },
}

MAIL_FLAG_SCHEMA: dict[str, Any] = {
    "description": (
        "Поставить или снять флаг письма (seen|unseen|flagged|unflagged). "
        "Требует mail.enabled: true и mail.allow_write: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "uid": _UID_PROPERTY,
            "flag": {
                "type": "string",
                "enum": list(FLAG_VALUES),
                "description": "Флаг: seen, unseen, flagged или unflagged.",
            },
            "folder": _FOLDER_PROPERTY,
            "account": _ACCOUNT_PROPERTY,
        },
        "required": ["uid", "flag"],
    },
}

MAIL_MOVE_SCHEMA: dict[str, Any] = {
    "description": (
        "Переместить письмо в другую папку. Требует mail.enabled: true и "
        "mail.allow_write: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "uid": _UID_PROPERTY,
            "target": {
                "type": "string",
                "minLength": 1,
                "description": "Папка назначения.",
            },
            "folder": _FOLDER_PROPERTY,
            "account": _ACCOUNT_PROPERTY,
        },
        "required": ["uid", "target"],
    },
}

MAIL_SEND_SCHEMA: dict[str, Any] = {
    "description": (
        "Отправить письмо (текст utf-8, вложения — файлы внутри рабочей "
        "области). Требует mail.enabled: true и mail.allow_write: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "to": {
                "type": "string",
                "minLength": 1,
                "description": "Получатель(и) через запятую.",
            },
            "subject": {
                "type": "string",
                "minLength": 1,
                "maxLength": SUBJECT_MAX_LENGTH,
                "description": "Тема письма (до 500 символов, без переводов строк).",
            },
            "text": {
                "type": "string",
                "minLength": 1,
                "maxLength": TEXT_MAX_LENGTH,
                "description": "Текст письма (до 50000 символов).",
            },
            "cc": {"type": "string", "default": "", "description": "Копия."},
            "bcc": {"type": "string", "default": "", "description": "Скрытая копия."},
            "reply_to_uid": {
                "type": "string",
                "pattern": r"^\d+$",
                "description": "UID письма, на которое отвечаем (In-Reply-To/References).",
            },
            "folder": _FOLDER_PROPERTY,
            "attachments": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Пути к файлам внутри рабочей области.",
            },
            "account": _ACCOUNT_PROPERTY,
        },
        "required": ["to", "subject", "text"],
    },
}

#: Переопределения зависимостей для тестов/интеграции.
_RUNTIME: dict[str, Any] = {
    "config": None,
    "accounts_path": None,
    "service": None,
    "imap_factory": None,
    "smtp_factory": None,
}


def configure_mail_tools(
    config: Any = None,
    accounts_path: Any = None,
    service: Any = None,
    imap_factory: Any = None,
    smtp_factory: Any = None,
) -> None:
    """Подменить зависимости почтовых инструментов (для тестов)."""
    _RUNTIME["config"] = config
    _RUNTIME["accounts_path"] = accounts_path
    _RUNTIME["service"] = service
    _RUNTIME["imap_factory"] = imap_factory
    _RUNTIME["smtp_factory"] = smtp_factory


def reset_mail_tools() -> None:
    """Сбросить переопределения почтовых инструментов."""
    for key in _RUNTIME:
        _RUNTIME[key] = None


def load_mail_config() -> MailConfig:
    """Прочитать секцию ``mail``: override → YAML профиля → дефолты.

    Ошибка чтения или разбора превращается в ``MailUsageError`` с
    замаскированным текстом.
    """
    override = _RUNTIME.get("config")
    if isinstance(override, MailConfig):
        return override
    if isinstance(override, dict):
        try:
            return mail_config_from_dict(override)
        except ConfigError as exc:
            raise MailUsageError(mask_text(str(exc))) from None
    try:
        import yaml

        from prokop.config import config_path
        from prokop.home import home_dir

        path = config_path(home_dir())
        if not path.exists():
            return MailConfig()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 — конфигурация недоступна
        raise MailUsageError(
            f"не удалось прочитать конфигурацию профиля: {mask_text(str(exc))}"
        ) from None
    section = data.get("mail") if isinstance(data, dict) else None
    try:
        return mail_config_from_dict(section)
    except Exception as exc:  # noqa: BLE001 — ConfigError → ошибка инструмента
        raise MailUsageError(mask_text(str(exc))) from None


def _get_service(config: Optional[MailConfig] = None) -> MailService:
    service = _RUNTIME.get("service")
    if service is not None:
        return service
    cfg = config if isinstance(config, MailConfig) else load_mail_config()
    accounts_path = _RUNTIME.get("accounts_path")
    if accounts_path is None:
        from prokop.home import home_dir

        accounts_path = mail_creds_path(home_dir(), cfg, os.environ)
    return MailService(
        cfg,
        accounts_path,
        imap_factory=_RUNTIME.get("imap_factory"),
        smtp_factory=_RUNTIME.get("smtp_factory"),
    )


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


async def _execute(tool_name: str, work: Any) -> str:
    try:
        result = await asyncio.to_thread(work)
    except MailError as exc:
        message = mask_text(str(exc))
        log.warning("%s error=%s", tool_name, message)
        return _error(f"{tool_name}: {message}")
    except Exception as exc:  # noqa: BLE001 — исключение не выходит в цикл хода
        log.warning("%s error=%s", tool_name, type(exc).__name__)
        return _error(f"{tool_name}: внутренняя ошибка ({type(exc).__name__})")
    return json.dumps(result, ensure_ascii=False)


def _opt_str(value: Any, name: str, *, max_length: int = 500) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MailUsageError(f"{name}: ожидается строка")
    text = value.strip()
    if not text:
        return None
    if len(text) > max_length:
        raise MailUsageError(f"{name}: строка длиннее {max_length} символов")
    return text


def _account_arg(value: Any) -> Optional[str]:
    return _opt_str(value, "account", max_length=200)


def _folder_arg(value: Any) -> str:
    if value is None:
        return "INBOX"
    if not isinstance(value, str) or not value.strip():
        raise MailUsageError("folder: ожидается непустая строка")
    return value


def _uid_arg(value: Any, name: str = "uid") -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise MailUsageError(f"{name} обязателен (только цифры)")
    try:
        return normalize_uid(value)
    except MailUsageError:
        raise MailUsageError(f"{name} обязателен (только цифры)") from None


def _limit_arg(value: Any, *, minimum: int, maximum: int, name: str = "limit") -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise MailUsageError(f"{name}: ожидается целое число {minimum}..{maximum}")
    if value < minimum or value > maximum:
        raise MailUsageError(f"{name}: ожидается целое число {minimum}..{maximum}")
    return value


def _bool_arg(value: Any, name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise MailUsageError(f"{name}: ожидается логическое значение")
    return value


async def handle_mail_accounts(account: Any = None, **_: Any) -> str:
    """Обработчик ``mail_accounts``."""

    def work() -> dict[str, Any]:
        _account_arg(account)
        return _get_service().accounts()

    return await _execute(MAIL_ACCOUNTS, work)


async def handle_mail_folders(account: Any = None, **_: Any) -> str:
    """Обработчик ``mail_folders``."""

    def work() -> dict[str, Any]:
        acc = _account_arg(account)
        return _get_service().folders(account=acc)

    return await _execute(MAIL_FOLDERS, work)


async def handle_mail_list(
    account: Any = None,
    folder: Any = "INBOX",
    limit: Any = None,
    unread_only: Any = False,
    **_: Any,
) -> str:
    """Обработчик ``mail_list``."""

    def work() -> dict[str, Any]:
        acc = _account_arg(account)
        folder_name = _folder_arg(folder)
        limit_value = _limit_arg(
            limit, minimum=LIST_LIMIT_MIN, maximum=LIST_LIMIT_MAX
        )
        unread = _bool_arg(unread_only, "unread_only")
        return _get_service().list_messages(
            account=acc,
            folder=folder_name,
            limit=limit_value,
            unread_only=unread,
        )

    return await _execute(MAIL_LIST, work)


async def handle_mail_search(**kwargs: Any) -> str:
    """Обработчик ``mail_search`` (аргумент ``from`` приходит в kwargs)."""

    def work() -> dict[str, Any]:
        acc = _account_arg(kwargs.get("account"))
        folder_name = _folder_arg(kwargs.get("folder", "INBOX"))
        text = _opt_str(kwargs.get("text"), "text")
        from_value = _opt_str(kwargs.get("from"), "from")
        to_value = _opt_str(kwargs.get("to"), "to")
        subject = _opt_str(kwargs.get("subject"), "subject")
        since = _opt_str(kwargs.get("since"), "since", max_length=40)
        before = _opt_str(kwargs.get("before"), "before", max_length=40)
        unread = _bool_arg(kwargs.get("unread"), "unread")
        flagged = _bool_arg(kwargs.get("flagged"), "flagged")
        limit_value = _limit_arg(
            kwargs.get("limit"),
            minimum=SEARCH_LIMIT_MIN,
            maximum=SEARCH_LIMIT_MAX,
        )
        return _get_service().search(
            account=acc,
            folder=folder_name,
            text=text,
            from_=from_value,
            to=to_value,
            subject=subject,
            since=since,
            before=before,
            unread=unread,
            flagged=flagged,
            limit=limit_value,
        )

    return await _execute(MAIL_SEARCH, work)


async def handle_mail_read(
    uid: Any = None,
    folder: Any = "INBOX",
    max_chars: Any = None,
    account: Any = None,
    **_: Any,
) -> str:
    """Обработчик ``mail_read``."""

    def work() -> dict[str, Any]:
        uid_text = _uid_arg(uid)
        folder_name = _folder_arg(folder)
        acc = _account_arg(account)
        max_chars_value = _limit_arg(
            max_chars,
            minimum=MAX_CHARS_MIN,
            maximum=MAX_CHARS_MAX,
            name="max_chars",
        )
        return _get_service().read(
            uid=uid_text,
            folder=folder_name,
            account=acc,
            max_chars=max_chars_value,
        )

    return await _execute(MAIL_READ, work)


async def handle_mail_attachments(
    uid: Any = None,
    folder: Any = "INBOX",
    dest: Any = None,
    account: Any = None,
    **_: Any,
) -> str:
    """Обработчик ``mail_attachments``."""

    def work() -> dict[str, Any]:
        uid_text = _uid_arg(uid)
        folder_name = _folder_arg(folder)
        acc = _account_arg(account)
        if not isinstance(dest, str) or not dest.strip():
            raise MailUsageError(
                "dest обязателен (каталог внутри рабочей области)"
            )
        return _get_service().attachments(
            uid=uid_text,
            folder=folder_name,
            dest=dest.strip(),
            account=acc,
        )

    return await _execute(MAIL_ATTACHMENTS, work)


async def handle_mail_flag(
    uid: Any = None,
    flag: Any = None,
    folder: Any = "INBOX",
    account: Any = None,
    **_: Any,
) -> str:
    """Обработчик ``mail_flag``."""

    def work() -> dict[str, Any]:
        uid_text = _uid_arg(uid)
        folder_name = _folder_arg(folder)
        acc = _account_arg(account)
        if not isinstance(flag, str) or flag not in FLAG_VALUES:
            raise MailUsageError(
                "flag должен быть seen|unseen|flagged|unflagged"
            )
        return _get_service().flag(
            uid=uid_text, flag=flag, folder=folder_name, account=acc
        )

    return await _execute(MAIL_FLAG, work)


async def handle_mail_move(
    uid: Any = None,
    target: Any = None,
    folder: Any = "INBOX",
    account: Any = None,
    **_: Any,
) -> str:
    """Обработчик ``mail_move``."""

    def work() -> dict[str, Any]:
        uid_text = _uid_arg(uid)
        folder_name = _folder_arg(folder)
        acc = _account_arg(account)
        if not isinstance(target, str) or not target.strip():
            raise MailUsageError("target обязателен (папка назначения)")
        return _get_service().move(
            uid=uid_text,
            target=target.strip(),
            folder=folder_name,
            account=acc,
        )

    return await _execute(MAIL_MOVE, work)


async def handle_mail_send(
    to: Any = None,
    subject: Any = None,
    text: Any = None,
    cc: Any = "",
    bcc: Any = "",
    reply_to_uid: Any = None,
    folder: Any = "INBOX",
    attachments: Any = None,
    account: Any = None,
    **_: Any,
) -> str:
    """Обработчик ``mail_send``."""

    def work() -> dict[str, Any]:
        if not isinstance(to, str) or not to.strip():
            raise MailUsageError("to обязателен")
        if not isinstance(subject, str) or not subject.strip():
            raise MailUsageError("subject обязателен")
        subject_clean = validate_header_value(subject, "subject")
        if not subject_clean:
            raise MailUsageError("subject обязателен")
        if len(subject_clean) > SUBJECT_MAX_LENGTH:
            raise MailUsageError(
                f"subject: длиннее {SUBJECT_MAX_LENGTH} символов"
            )
        if not isinstance(text, str) or not text.strip():
            raise MailUsageError("text обязателен")
        if len(text) > TEXT_MAX_LENGTH:
            raise MailUsageError(f"text: длиннее {TEXT_MAX_LENGTH} символов")
        cc_value = "" if cc is None else cc
        if not isinstance(cc_value, str):
            raise MailUsageError("cc: ожидается строка")
        bcc_value = "" if bcc is None else bcc
        if not isinstance(bcc_value, str):
            raise MailUsageError("bcc: ожидается строка")
        reply_uid = None
        if reply_to_uid is not None and str(reply_to_uid).strip() != "":
            reply_uid = _uid_arg(reply_to_uid, "reply_to_uid")
        folder_name = _folder_arg(folder)
        acc = _account_arg(account)
        attach_paths: Optional[list[str]] = None
        if attachments is not None:
            if not isinstance(attachments, list):
                raise MailUsageError("attachments: ожидается массив строк")
            attach_paths = []
            for item in attachments:
                if not isinstance(item, str) or not item.strip():
                    raise MailUsageError(
                        "attachments: каждый элемент должен быть непустой строкой"
                    )
                attach_paths.append(item)
        return _get_service().send(
            to=to.strip(),
            subject=subject_clean,
            text=text,
            cc=cc_value,
            bcc=bcc_value,
            reply_to_uid=reply_uid,
            folder=folder_name,
            attachments=attach_paths,
            account=acc,
        )

    return await _execute(MAIL_SEND, work)


_TOOLS: tuple[tuple[str, dict[str, Any], Any, int], ...] = (
    (MAIL_ACCOUNTS, MAIL_ACCOUNTS_SCHEMA, handle_mail_accounts, RESULT_LIMIT_ACCOUNTS),
    (MAIL_FOLDERS, MAIL_FOLDERS_SCHEMA, handle_mail_folders, RESULT_LIMIT_FOLDERS),
    (MAIL_LIST, MAIL_LIST_SCHEMA, handle_mail_list, RESULT_LIMIT_LIST),
    (MAIL_SEARCH, MAIL_SEARCH_SCHEMA, handle_mail_search, RESULT_LIMIT_SEARCH),
    (MAIL_READ, MAIL_READ_SCHEMA, handle_mail_read, RESULT_LIMIT_READ),
    (
        MAIL_ATTACHMENTS,
        MAIL_ATTACHMENTS_SCHEMA,
        handle_mail_attachments,
        RESULT_LIMIT_ATTACHMENTS,
    ),
    (MAIL_FLAG, MAIL_FLAG_SCHEMA, handle_mail_flag, RESULT_LIMIT_SHORT),
    (MAIL_MOVE, MAIL_MOVE_SCHEMA, handle_mail_move, RESULT_LIMIT_SHORT),
    (MAIL_SEND, MAIL_SEND_SCHEMA, handle_mail_send, RESULT_LIMIT_SHORT),
)


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать 9 инструментов ``mail`` (идемпотентно)."""
    reg = registry or get_registry()
    for name, schema, handler, result_limit in _TOOLS:
        if reg.get(name) is None:
            register(
                name,
                TOOLSET,
                schema,
                handler,
                result_limit=result_limit,
                registry=reg,
            )


register_tools()


__all__ = [
    "MAIL_ACCOUNTS_SCHEMA",
    "MAIL_ATTACHMENTS_SCHEMA",
    "MAIL_FLAG_SCHEMA",
    "MAIL_FOLDERS_SCHEMA",
    "MAIL_LIST_SCHEMA",
    "MAIL_MOVE_SCHEMA",
    "MAIL_READ_SCHEMA",
    "MAIL_SEARCH_SCHEMA",
    "MAIL_SEND_SCHEMA",
    "TOOLSET",
    "configure_mail_tools",
    "handle_mail_accounts",
    "handle_mail_attachments",
    "handle_mail_flag",
    "handle_mail_folders",
    "handle_mail_list",
    "handle_mail_move",
    "handle_mail_read",
    "handle_mail_search",
    "handle_mail_send",
    "load_mail_config",
    "register_tools",
    "reset_mail_tools",
]

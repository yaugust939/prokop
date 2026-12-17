"""CLI почты: подкоманды ``prokop mail accounts|folders|list|search|read|flag|send``.

- ``mail accounts`` — аккаунты из ``mail.json`` без сети;
- ``mail folders|list|search|read`` — чтение IMAP без ``\\Seen``;
- ``mail flag`` — поставить/снять флаг (``allow_write: true``);
- ``mail send`` — отправить письмо (``allow_write: true``); ``--text-file`` и
  ``--attach`` — только файлы внутри рабочей области, не секретные имена,
  политика путей профиля (``read``).

Коды возврата: ``0`` — успех, ``1`` — выключенная почта, ошибки
аргументов/конфигурации/кредов/неизвестный аккаунт/read-only/лимиты
(``MailUsageError``/``ValueError``/``ConfigError``), ``2`` — сеть/IMAP/SMTP
(``MailRuntimeError``). Ошибки печатаются в stderr как ``ошибка: …`` без
секретов (сообщения сервиса уже проходят редакцию).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, CliError, Context, Result
from prokop.mail import (
    MailConfig,
    MailError,
    MailRuntimeError,
    MailUsageError,
    MailService,
    mail_config_from_dict,
    mail_creds_path,
)
from prokop.security.policy import get_policy
from prokop.security.redact import mask_text
from prokop.tools import chat_file


def load_mail_config(ctx: Context) -> MailConfig:
    """Прочитать и строго разобрать секцию ``mail`` конфигурации профиля."""
    config = ctx.config_loader(ctx.home)
    return mail_config_from_dict(getattr(config, "mail", None))


def build_mail_service(ctx: Context, cfg: MailConfig) -> MailService:
    """Собрать :class:`MailService` по конфигурации и пути кредов профиля."""
    accounts_path = mail_creds_path(ctx.home, cfg, ctx.env)
    return MailService(cfg, accounts_path)


def _mail_service(ctx: Context) -> tuple[MailConfig, Any]:
    cfg = load_mail_config(ctx)
    if not cfg.enabled:
        raise CliError("почта выключена (mail.enabled: true)", EXIT_USAGE)
    return cfg, build_mail_service(ctx, cfg)


def _call(func: Any, *args: Any, **kwargs: Any) -> Any:
    """Вызвать метод сервиса, переводя ошибки домена в коды CLI."""
    try:
        return func(*args, **kwargs)
    except MailUsageError as exc:
        raise CliError(mask_text(str(exc)), EXIT_USAGE) from None
    except MailRuntimeError as exc:
        raise CliError(mask_text(str(exc)), EXIT_RUNTIME) from None
    except MailError as exc:
        raise CliError(mask_text(str(exc)), EXIT_USAGE) from None
    except ValueError as exc:
        raise CliError(mask_text(str(exc)), EXIT_USAGE) from None


def _resolve_workspace_file(path: Any, *, label: str) -> Path:
    """Проверить файл внутри workspace и политику путей ``read``."""
    try:
        resolved = chat_file.resolve_file(path)
    except chat_file.ChatFileError as exc:
        raise CliError(f"{label}: {exc}", EXIT_USAGE) from None
    except Exception:  # noqa: BLE001 — ошибка проверки пути не роняет CLI
        raise CliError(f"{label}: не удалось проверить путь", EXIT_USAGE) from None
    try:
        decision = get_policy().check_path(str(resolved), mode="read")
    except Exception:  # noqa: BLE001 — политика недоступна: не блокируем сверх меры
        decision = None
    if decision is not None and not decision.allowed:
        raise CliError(f"{label}: запрещено политикой безопасности", EXIT_USAGE)
    return resolved


def _read_text_file(path: str) -> str:
    resolved = _resolve_workspace_file(path, label="--text-file")
    try:
        return resolved.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        raise CliError(
            f"--text-file: не удалось прочитать {path}", EXIT_USAGE
        ) from None


def _messages_text(messages: list[Any]) -> str:
    lines: list[str] = []
    for item in messages:
        if not isinstance(item, dict):
            lines.append(str(item))
            continue
        lines.append(
            "\t".join(
                [
                    str(item.get("uid", "")),
                    str(item.get("date", "")),
                    str(item.get("from", "")),
                    str(item.get("subject", "")),
                ]
            )
        )
    return "\n".join(lines) if lines else "Писем нет."


def _read_text(data: dict[str, Any]) -> str:
    lines = [
        f"Аккаунт: {data.get('account', '')}",
        f"Папка: {data.get('folder', '')}",
        f"UID: {data.get('uid', '')}",
        f"Дата: {data.get('date', '')}",
        f"От: {data.get('from', '')}",
        f"Кому: {data.get('to', '')}",
    ]
    if data.get("cc"):
        lines.append(f"Копия: {data.get('cc')}")
    lines.append(f"Тема: {data.get('subject', '')}")
    if data.get("message_id"):
        lines.append(f"Message-ID: {data.get('message_id')}")
    attachments = data.get("attachments") or []
    if attachments:
        parts = []
        for item in attachments:
            if isinstance(item, dict):
                parts.append(
                    f"{item.get('filename', '')} "
                    f"({item.get('content_type', '')}, {item.get('size', 0)} байт)"
                )
            else:
                parts.append(str(item))
        lines.append("Вложения: " + ", ".join(parts))
    else:
        lines.append("Вложения: нет")
    lines.append("")
    lines.append(str(data.get("text") or ""))
    if data.get("truncated"):
        lines.append("")
        lines.append("… текст усечён (--max-chars)")
    return "\n".join(lines)


# --- команды ---------------------------------------------------------------


def mail_accounts(ctx: Context) -> Result:
    """Показать аккаунты из ``mail.json`` без сети (``prokop mail accounts``)."""
    _cfg, service = _mail_service(ctx)
    data = _call(service.accounts)
    allow = "true" if data.get("allow_write") else "false"
    lines: list[str] = []
    for item in data.get("accounts") or []:
        if not isinstance(item, dict):
            continue
        lines.append(
            "\t".join(
                [
                    str(item.get("account", "")),
                    str(item.get("login", "")),
                    "default" if item.get("default") else "-",
                    f"allow_write={allow}",
                ]
            )
        )
    text = "\n".join(lines) if lines else "Аккаунты не найдены."
    return Result(data=data, text=text)


def mail_folders(ctx: Context, *, account: Optional[str] = None) -> Result:
    """Показать папки IMAP-аккаунта (``prokop mail folders``)."""
    _cfg, service = _mail_service(ctx)
    data = _call(service.folders, account=account)
    lines: list[str] = []
    for item in data.get("folders") or []:
        if not isinstance(item, dict):
            lines.append(str(item))
            continue
        name = str(item.get("name", ""))
        flags = item.get("flags") or []
        if isinstance(flags, (list, tuple)):
            flags_text = ",".join(str(flag) for flag in flags)
        else:
            flags_text = str(flags)
        lines.append(f"{name}\t{flags_text}" if flags_text else name)
    text = "\n".join(lines) if lines else "Папок нет."
    return Result(data=data, text=text)


def mail_list(
    ctx: Context,
    *,
    account: Optional[str] = None,
    folder: str = "INBOX",
    limit: Optional[int] = None,
    unread: bool = False,
) -> Result:
    """Показать последние письма папки (``prokop mail list``)."""
    _cfg, service = _mail_service(ctx)
    data = _call(
        service.list_messages,
        account=account,
        folder=folder,
        limit=limit,
        unread_only=bool(unread),
    )
    return Result(data=data, text=_messages_text(data.get("messages") or []))


def mail_search(
    ctx: Context,
    *,
    account: Optional[str] = None,
    folder: str = "INBOX",
    text: Optional[str] = None,
    from_addr: Optional[str] = None,
    to_addr: Optional[str] = None,
    subject: Optional[str] = None,
    since: Optional[str] = None,
    before: Optional[str] = None,
    unread: bool = False,
    flagged: bool = False,
    limit: Optional[int] = None,
) -> Result:
    """Поиск писем по критериям IMAP (``prokop mail search``)."""
    _cfg, service = _mail_service(ctx)
    data = _call(
        service.search,
        account=account,
        folder=folder,
        text=text,
        from_=from_addr,
        to=to_addr,
        subject=subject,
        since=since,
        before=before,
        unread=bool(unread),
        flagged=bool(flagged),
        limit=limit,
    )
    return Result(data=data, text=_messages_text(data.get("messages") or []))


def mail_read(
    ctx: Context,
    uid: str,
    *,
    account: Optional[str] = None,
    folder: str = "INBOX",
    max_chars: Optional[int] = None,
) -> Result:
    """Прочитать письмо без ``\\Seen`` (``prokop mail read UID``)."""
    _cfg, service = _mail_service(ctx)
    data = _call(
        service.read,
        uid,
        folder=folder,
        account=account,
        max_chars=max_chars,
    )
    return Result(data=data, text=_read_text(data))


def mail_flag(
    ctx: Context,
    uid: str,
    flag: str,
    *,
    account: Optional[str] = None,
    folder: str = "INBOX",
) -> Result:
    """Поставить/снять флаг письма (``prokop mail flag UID FLAG``)."""
    _cfg, service = _mail_service(ctx)
    data = _call(
        service.flag,
        uid,
        flag,
        folder=folder,
        account=account,
    )
    text = (
        f"OK · {data.get('flag', flag)} · uid={data.get('uid', uid)} · "
        f"{data.get('folder', folder)} · {data.get('account', '')}"
    )
    return Result(data=data, text=text)


def mail_send(
    ctx: Context,
    *,
    to: str,
    subject: str,
    text: Optional[str] = None,
    text_file: Optional[str] = None,
    cc: str = "",
    bcc: str = "",
    attach: Optional[list[str]] = None,
    reply_to_uid: Optional[str] = None,
    folder: str = "INBOX",
    account: Optional[str] = None,
) -> Result:
    """Отправить письмо (``prokop mail send``); нужен ``allow_write: true``."""
    _cfg, service = _mail_service(ctx)
    if text_file is not None:
        body = _read_text_file(text_file)
    else:
        body = text if text is not None else ""
    attachments: list[str] = []
    for raw_path in attach or []:
        _resolve_workspace_file(raw_path, label="--attach")
        attachments.append(raw_path)
    data = _call(
        service.send,
        to,
        subject,
        body,
        cc=cc or "",
        bcc=bcc or "",
        reply_to_uid=reply_to_uid,
        folder=folder,
        attachments=attachments or None,
        account=account,
    )
    to_text = str(data.get("to", to))
    subject_text = str(data.get("subject", subject))
    line = f"OK · отправлено · {to_text} · {subject_text}"
    if data.get("message_id"):
        line += f" · message_id={data.get('message_id')}"
    if data.get("attachments") is not None:
        line += f" · вложений {data.get('attachments')}"
    return Result(data=data, text=line)


__all__ = [
    "build_mail_service",
    "load_mail_config",
    "mail_accounts",
    "mail_folders",
    "mail_flag",
    "mail_list",
    "mail_read",
    "mail_search",
    "mail_send",
]

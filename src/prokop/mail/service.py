"""Почтовый сервис: аккаунты, чтение, вложения, запись и отправка.

Сервис собирает :class:`MailImap` и SMTP по конфигурации, применяет
лимиты ``mail.*``, проверяет ``allow_write`` (запись только при явном
разрешении), вложения — только внутри рабочей области, а логи и ошибки
очищает ``mask_text`` + ``make_scrubber(пароли)``. Тело, тема, пароли и
вложения в логи не попадают.
"""

from __future__ import annotations

import mimetypes
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

import email

from prokop.logging_setup import get_logger
from prokop.mail.accounts import (
    load_accounts_file,
    password_scrubber,
    resolve_account,
)
from prokop.mail.config import (
    MailConfig,
    MailError,
    MailRuntimeError,
    MailUsageError,
)
from prokop.mail.imap import (
    MailImap,
    build_search_criteria,
    normalize_uid,
    validate_folder_name,
)
from prokop.mail.message import (
    build_outgoing_message,
    decode_header_value,
    extract_body_text,
    list_attachments,
    parse_reply_headers,
    safe_attachment_name,
    validate_address_list,
    validate_header_value,
)
from prokop.mail.smtp import send_via_smtp
from prokop.security.policy import get_policy
from prokop.security.redact import mask_text
from prokop.tools import chat_file
from prokop.tools.command import workspace_root

log = get_logger("mail.service")

#: Пределы аргументов отправки.
SUBJECT_MAX_LENGTH = 500
TEXT_MAX_LENGTH = 50_000
MAX_CHARS_ARG_MIN = 500
MAX_CHARS_ARG_MAX = 100_000

_FLAGS = ("seen", "unseen", "flagged", "unflagged")


class MailService:
    """Сервис почты для инструментов и CLI."""

    def __init__(
        self,
        config: MailConfig,
        accounts_path: str | os.PathLike[str],
        *,
        imap_factory: Optional[Any] = None,
        smtp_factory: Optional[Any] = None,
        workspace_root_fn: Optional[Callable[[], Path]] = None,
        policy_getter: Optional[Callable[[], Any]] = None,
    ) -> None:
        if not isinstance(config, MailConfig):
            raise MailUsageError("mail: неверная конфигурация")
        if not config.enabled:
            raise MailUsageError("почта выключена (mail.enabled: true)")
        self.config = config
        self.accounts_path = Path(accounts_path)
        self._imap_factory = imap_factory
        self._smtp_factory = smtp_factory
        self._workspace_root_fn = workspace_root_fn or workspace_root
        self._policy_getter = policy_getter or get_policy
        self._accounts_cache: Any = None
        self._scrubber: Optional[Callable[[Any], str]] = None

    # ── служебное ─────────────────────────────────────────────────

    def _accounts_file(self) -> Any:
        if self._accounts_cache is None:
            accounts = load_accounts_file(self.accounts_path)
            self._accounts_cache = accounts
            self._scrubber = password_scrubber(accounts)
        return self._accounts_cache

    def _resolve(self, account: Optional[str]) -> Any:
        return resolve_account(self._accounts_file(), account)

    def _scrub(self, text: Any) -> str:
        message = mask_text(str(text))
        scrubber = self._scrubber
        if scrubber is not None:
            try:
                message = scrubber(message)
            except Exception:  # noqa: BLE001
                pass
        return message

    def _run(
        self,
        action: str,
        account: Optional[str],
        folder: Any,
        func: Callable[[Any], tuple[dict[str, Any], int]],
    ) -> dict[str, Any]:
        started = time.monotonic()
        label = account if isinstance(account, str) and account.strip() else "-"
        folder_label = folder if isinstance(folder, str) and folder.strip() else "-"
        try:
            acc = self._resolve(account)
            label = acc.name
            result, count = func(acc)
        except MailError as exc:
            message = self._scrub(str(exc))
            log.warning(
                "mail: %s account=%s folder=%s error=%s",
                action,
                label,
                folder_label,
                message,
            )
            if message == str(exc):
                raise
            raise exc.__class__(message) from None
        except Exception as exc:  # noqa: BLE001 — неожиданный сбой не течёт наружу
            log.warning(
                "mail: %s account=%s folder=%s error=%s",
                action,
                label,
                folder_label,
                type(exc).__name__,
            )
            raise MailRuntimeError(
                f"почта: операция не удалась ({type(exc).__name__})"
            ) from None
        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info(
            "mail: %s account=%s folder=%s count=%d ms=%d",
            action,
            label,
            folder_label,
            count,
            elapsed_ms,
        )
        return result

    def _imap(self, account: Any) -> MailImap:
        return MailImap(
            account,
            timeout=self.config.timeout_s,
            factory=self._imap_factory,
        )

    def _require_write(self) -> None:
        if not self.config.allow_write:
            raise MailUsageError("почта: запись выключена (mail.allow_write: true)")

    def _effective_limit(
        self, requested: Any, ceiling: int, name: str = "limit"
    ) -> int:
        if requested is None:
            return int(ceiling)
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise MailUsageError(f"{name}: ожидается целое число больше 0")
        return min(int(requested), int(ceiling))

    def _effective_chars(self, requested: Any) -> int:
        if requested is None:
            return int(self.config.max_chars)
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise MailUsageError("max_chars: ожидается целое число больше 0")
        return min(int(requested), int(self.config.max_chars))

    @staticmethod
    def _folder(folder: Any) -> str:
        return validate_folder_name(folder, label="folder")

    # ── публичные методы ──────────────────────────────────────────

    def accounts(self) -> dict[str, Any]:
        """Аккаунты из ``mail.json`` без сети: публичные поля и default."""
        started = time.monotonic()
        try:
            accounts = self._accounts_file()
            default_name = accounts.default
            if default_name is None and len(accounts.accounts) == 1:
                default_name = next(iter(accounts.accounts))
            entries: list[dict[str, Any]] = []
            for name, acc in accounts.accounts.items():
                item = acc.public()
                item["default"] = name == default_name
                entries.append(item)
            result = {
                "accounts": entries,
                "default": default_name,
                "allow_write": bool(self.config.allow_write),
                "count": len(entries),
            }
        except MailError as exc:
            message = self._scrub(str(exc))
            log.warning("mail: accounts account=- folder=- error=%s", message)
            if message == str(exc):
                raise
            raise exc.__class__(message) from None
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "mail: accounts account=- folder=- error=%s", type(exc).__name__
            )
            raise MailRuntimeError(
                f"почта: операция не удалась ({type(exc).__name__})"
            ) from None
        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info(
            "mail: %s account=%s folder=%s count=%d ms=%d",
            "accounts",
            "-",
            "-",
            result["count"],
            elapsed_ms,
        )
        return result

    def folders(self, account: Optional[str] = None) -> dict[str, Any]:
        """Список папок аккаунта."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            with self._imap(acc) as imap:
                folders = imap.list_folders()
            return (
                {"account": acc.name, "folders": folders, "count": len(folders)},
                len(folders),
            )

        return self._run("folders", account, "-", run)

    def list_messages(
        self,
        account: Optional[str] = None,
        folder: str = "INBOX",
        limit: Optional[int] = None,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        """Последние письма папки (новые первыми), без ``\\Seen``."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            folder_name = self._folder(folder)
            eff_limit = self._effective_limit(limit, self.config.max_list)
            if not isinstance(unread_only, bool):
                raise MailUsageError("unread_only: ожидается логическое значение")
            with self._imap(acc) as imap:
                messages = imap.list_messages(folder_name, eff_limit, unread_only)
            return (
                {
                    "account": acc.name,
                    "folder": folder_name,
                    "messages": messages,
                    "count": len(messages),
                },
                len(messages),
            )

        return self._run("list", account, folder, run)

    def search(
        self,
        account: Optional[str] = None,
        folder: str = "INBOX",
        text: Optional[str] = None,
        from_: Optional[str] = None,
        to: Optional[str] = None,
        subject: Optional[str] = None,
        since: Optional[str] = None,
        before: Optional[str] = None,
        unread: bool = False,
        flagged: bool = False,
        limit: Optional[int] = None,
    ) -> dict[str, Any]:
        """Поиск писем по критериям IMAP, без ``\\Seen``."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            folder_name = self._folder(folder)
            eff_limit = self._effective_limit(
                limit, self.config.max_search_results
            )
            criteria = build_search_criteria(
                text=text,
                from_=from_,
                to=to,
                subject=subject,
                since=since,
                before=before,
                unread=unread,
                flagged=flagged,
            )
            with self._imap(acc) as imap:
                messages = imap.search_messages(folder_name, criteria, eff_limit)
            return (
                {
                    "account": acc.name,
                    "folder": folder_name,
                    "criteria": criteria,
                    "messages": messages,
                    "count": len(messages),
                },
                len(messages),
            )

        return self._run("search", account, folder, run)

    def read(
        self,
        uid: Any,
        folder: str = "INBOX",
        account: Optional[str] = None,
        max_chars: Optional[int] = None,
    ) -> dict[str, Any]:
        """Прочитать письмо (без ``\\Seen``): заголовки, вложения, текст."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            folder_name = self._folder(folder)
            uid_text = normalize_uid(uid)
            eff_chars = self._effective_chars(max_chars)
            with self._imap(acc) as imap:
                raw = imap.fetch_message(
                    folder_name, uid_text, self.config.max_message_bytes
                )
            try:
                msg = email.message_from_bytes(raw)
            except Exception:  # noqa: BLE001 — битое письмо не роняет чтение
                msg = email.message_from_string("")
            body = extract_body_text(msg)
            truncated = len(body) > eff_chars
            if truncated:
                body = body[:eff_chars]
            attachments = [att.public() for att in list_attachments(msg)]
            result = {
                "account": acc.name,
                "folder": folder_name,
                "uid": int(uid_text),
                "date": decode_header_value(msg.get("Date") or ""),
                "from": decode_header_value(msg.get("From") or ""),
                "to": decode_header_value(msg.get("To") or ""),
                "cc": decode_header_value(msg.get("Cc") or ""),
                "subject": decode_header_value(msg.get("Subject") or ""),
                "message_id": str(msg.get("Message-ID") or "").strip(),
                "attachments": attachments,
                "text": body,
                "truncated": truncated,
            }
            return result, 1

        return self._run("read", account, folder, run)

    def _resolve_dest(self, dest: Any) -> Path:
        if not isinstance(dest, str) or not dest.strip():
            raise MailUsageError(
                "dest: ожидается непустой путь каталога внутри рабочей области"
            )
        text = dest.strip()
        if "\x00" in text:
            raise MailUsageError("dest: путь вне рабочей области (NUL)")
        if ".." in Path(text).parts:
            raise MailUsageError("dest: путь вне рабочей области («..» запрещён)")
        try:
            root = Path(self._workspace_root_fn()).resolve()
        except (OSError, ValueError):
            raise MailUsageError("dest: рабочая область недоступна") from None
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, ValueError):
            raise MailUsageError("dest: путь вне рабочей области") from None
        if resolved != root and root not in resolved.parents:
            raise MailUsageError("dest: путь вне рабочей области")
        try:
            decision = self._policy_getter().check_path(str(resolved), mode="write")
        except Exception:  # noqa: BLE001 — политика недоступна: не блокируем сверх меры
            decision = None
        if decision is not None and not decision.allowed:
            raise MailUsageError("dest: каталог запрещён политикой безопасности")
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise MailUsageError("dest: не удалось создать каталог") from None
        if not resolved.is_dir():
            raise MailUsageError("dest: не является каталогом")
        return resolved

    @staticmethod
    def _unique_path(dest_dir: Path, name: str) -> Path:
        base = safe_attachment_name(name)
        stem, ext = os.path.splitext(base)
        candidate = dest_dir / base
        counter = 2
        while candidate.exists():
            candidate = dest_dir / f"{stem}_{counter}{ext}"
            counter += 1
        return candidate

    def attachments(
        self,
        uid: Any,
        folder: str = "INBOX",
        dest: str = ".",
        account: Optional[str] = None,
    ) -> dict[str, Any]:
        """Сохранить вложения письма в каталог внутри workspace."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            folder_name = self._folder(folder)
            uid_text = normalize_uid(uid)
            dest_dir = self._resolve_dest(dest)
            with self._imap(acc) as imap:
                raw = imap.fetch_message(
                    folder_name, uid_text, self.config.max_message_bytes
                )
            try:
                msg = email.message_from_bytes(raw)
            except Exception:  # noqa: BLE001
                msg = email.message_from_string("")
            files = list_attachments(msg)
            saved: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            for att in files:
                if len(saved) >= self.config.max_attachments:
                    skipped.append(
                        {
                            "filename": att.filename,
                            "reason": "превышен лимит числа вложений (mail.max_attachments)",
                        }
                    )
                    continue
                if att.size > self.config.max_attachment_bytes:
                    skipped.append(
                        {
                            "filename": att.filename,
                            "reason": "вложение больше лимита mail.max_attachment_bytes",
                        }
                    )
                    continue
                target = self._unique_path(dest_dir, att.filename)
                try:
                    with open(target, "xb") as handle:
                        handle.write(att.data)
                except FileExistsError:
                    target = self._unique_path(dest_dir, att.filename)
                    with open(target, "xb") as handle:
                        handle.write(att.data)
                except OSError:
                    raise MailUsageError("не удалось сохранить вложение") from None
                saved.append(
                    {
                        "filename": target.name,
                        "path": str(target),
                        "size": att.size,
                    }
                )
            result = {
                "account": acc.name,
                "folder": folder_name,
                "uid": int(uid_text),
                "saved": saved,
                "skipped": skipped,
                "count": len(saved),
            }
            return result, len(saved)

        return self._run("attachments", account, folder, run)

    def flag(
        self,
        uid: Any,
        flag: str,
        folder: str = "INBOX",
        account: Optional[str] = None,
    ) -> dict[str, Any]:
        """Поставить/снять флаг (только при ``allow_write: true``)."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            self._require_write()
            folder_name = self._folder(folder)
            uid_text = normalize_uid(uid)
            if not isinstance(flag, str) or flag not in _FLAGS:
                raise MailUsageError("flag должен быть seen|unseen|flagged|unflagged")
            with self._imap(acc) as imap:
                imap.set_flag(folder_name, uid_text, flag)
            return (
                {
                    "ok": True,
                    "account": acc.name,
                    "folder": folder_name,
                    "uid": int(uid_text),
                    "flag": flag,
                },
                1,
            )

        return self._run("flag", account, folder, run)

    def move(
        self,
        uid: Any,
        target: str,
        folder: str = "INBOX",
        account: Optional[str] = None,
    ) -> dict[str, Any]:
        """Переместить письмо в папку ``target`` (только при ``allow_write``)."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            self._require_write()
            folder_name = self._folder(folder)
            target_name = validate_folder_name(target, label="target")
            uid_text = normalize_uid(uid)
            with self._imap(acc) as imap:
                imap.move(folder_name, uid_text, target_name)
            return (
                {
                    "ok": True,
                    "account": acc.name,
                    "folder": folder_name,
                    "uid": int(uid_text),
                    "target": target_name,
                },
                1,
            )

        return self._run("move", account, folder, run)

    def _attachment_items(self, attachments: Any) -> list[tuple[str, bytes, str]]:
        if attachments is None:
            return []
        if isinstance(attachments, str):
            raw_paths: list[Any] = [attachments]
        elif isinstance(attachments, (list, tuple)):
            raw_paths = list(attachments)
        else:
            raise MailUsageError("attachments: ожидается список путей")
        if len(raw_paths) > self.config.max_attachments:
            raise MailUsageError(
                f"вложений больше лимита mail.max_attachments ({self.config.max_attachments})"
            )
        items: list[tuple[str, bytes, str]] = []
        for raw_path in raw_paths:
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise MailUsageError("вложение: путь должен быть непустой строкой")
            try:
                resolved = chat_file.resolve_file(raw_path)
            except chat_file.ChatFileError as exc:
                raise MailUsageError(f"вложение: {exc}") from None
            try:
                decision = self._policy_getter().check_path(
                    str(resolved), mode="read"
                )
            except Exception:  # noqa: BLE001
                decision = None
            if decision is not None and not decision.allowed:
                raise MailUsageError("вложение запрещено политикой безопасности")
            try:
                size = resolved.stat().st_size
            except OSError:
                raise MailUsageError("вложение недоступно") from None
            if size > self.config.max_attachment_bytes:
                raise MailUsageError(
                    "вложение больше лимита mail.max_attachment_bytes"
                )
            try:
                data = resolved.read_bytes()
            except OSError:
                raise MailUsageError("вложение недоступно") from None
            name = safe_attachment_name(resolved.name)
            content_type = (
                mimetypes.guess_type(name)[0] or "application/octet-stream"
            )
            items.append((name, data, content_type))
        return items

    def send(
        self,
        to: Any,
        subject: Any,
        text: Any,
        cc: Any = "",
        bcc: Any = "",
        reply_to_uid: Any = None,
        folder: str = "INBOX",
        attachments: Any = None,
        account: Optional[str] = None,
    ) -> dict[str, Any]:
        """Отправить письмо (только при ``allow_write: true``)."""

        def run(acc: Any) -> tuple[dict[str, Any], int]:
            self._require_write()
            folder_name = self._folder(folder)
            to_list = validate_address_list(to)
            if not to_list:
                raise MailUsageError("to: не задан адрес получателя")
            to_text = ", ".join(to_list)
            cc_list = validate_address_list(cc)
            cc_text = ", ".join(cc_list)
            bcc_list = validate_address_list(bcc)
            bcc_text = ", ".join(bcc_list)

            subject_text = validate_header_value(subject, "subject")
            if not subject_text:
                raise MailUsageError("subject: не задан")
            if len(subject_text) > SUBJECT_MAX_LENGTH:
                raise MailUsageError(
                    f"subject: длиннее {SUBJECT_MAX_LENGTH} символов"
                )
            if not isinstance(text, str):
                raise MailUsageError("text: ожидается строка")
            if not text.strip():
                raise MailUsageError("text: не задан")
            if len(text) > TEXT_MAX_LENGTH:
                raise MailUsageError(f"text: длиннее {TEXT_MAX_LENGTH} символов")

            attachment_items = self._attachment_items(attachments)

            reply_headers = None
            if reply_to_uid is not None and str(reply_to_uid).strip() != "":
                reply_uid = normalize_uid(reply_to_uid)
                with self._imap(acc) as imap:
                    raw_headers = imap.fetch_headers(folder_name, reply_uid)
                mid, refs, _subj = parse_reply_headers(raw_headers)
                reply_headers = {"message_id": mid, "references": refs}

            msg = build_outgoing_message(
                acc,
                to=to_text,
                subject=subject_text,
                text=text,
                cc=cc_text,
                bcc=bcc_text,
                reply_headers=reply_headers,
                attachments=attachment_items,
            )
            message_id = str(msg.get("Message-ID") or "").strip()
            send_kwargs: dict[str, Any] = {}
            if self._smtp_factory is not None:
                send_kwargs["smtp_ssl_factory"] = self._smtp_factory
                send_kwargs["smtp_factory"] = self._smtp_factory
            send_via_smtp(
                acc,
                msg,
                timeout=self.config.timeout_s,
                **send_kwargs,
            )
            return (
                {
                    "ok": True,
                    "sent": True,
                    "account": acc.name,
                    "to": to_text,
                    "cc": cc_text,
                    "subject": subject_text,
                    "message_id": message_id,
                    "attachments": len(attachment_items),
                },
                1,
            )

        return self._run("send", account, folder, run)


__all__ = ["MailService"]

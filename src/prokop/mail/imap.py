"""IMAP-клиент почты (stdlib ``imaplib``) без сети в тестах.

Ключевой инвариант: чтение (список, поиск, письмо, заголовки) НЕ ставит
``\\Seen`` — папка выбирается с ``readonly=True``, тело и заголовки
читаются через ``BODY.PEEK[...]``. Явные флаги и перемещение — только
через :meth:`MailImap.set_flag` / :meth:`MailImap.move`.

Фабрика соединения инжектируется: ``factory(host, port, ssl_context=...,
timeout=...)``; по умолчанию — ``imaplib.IMAP4_SSL`` с
``ssl.create_default_context()``. Ошибки сети/IMAP превращаются в
:class:`MailRuntimeError` с обобщённым текстом (без ответа сервера и
пароля).
"""

from __future__ import annotations

import datetime as _dt
import email
import imaplib
import re
import socket
import ssl
from typing import Any, Iterable, Optional, Sequence, Union

from prokop.logging_setup import get_logger
from prokop.mail.config import MailRuntimeError, MailUsageError
from prokop.mail.message import (
    decode_header_value,
    decode_mutf7,
    encode_mutf7,
)

log = get_logger("mail.imap")

#: Английские месяцы для IMAP-дат (без локали).
MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_MONTH_LOOKUP = {name.upper(): index + 1 for index, name in enumerate(MONTHS)}

#: Допустимые флаги для ``set_flag``: имя → (операция, IMAP-флаг).
FLAG_OPS = {
    "seen": ("+", "\\Seen"),
    "unseen": ("-", "\\Seen"),
    "flagged": ("+", "\\Flagged"),
    "unflagged": ("-", "\\Flagged"),
}

_UID_RE = re.compile(r"^\d+$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_IMAP_DATE_RE = re.compile(r"^(\d{2})-([A-Za-z]{3})-(\d{4})$")
_SEARCH_TEXT_RE = re.compile(
    r'^(FROM|TO|SUBJECT|TEXT) "([^"\r\n\x00]*)"$', re.IGNORECASE
)
_LIST_RE = re.compile(
    r'^\((?P<flags>[^)]*)\)\s+(?P<sep>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$',
    re.IGNORECASE,
)
_META_UID_RE = re.compile(r"\bUID\s+(\d+)", re.IGNORECASE)
_META_FLAGS_RE = re.compile(r"\bFLAGS\s+\(([^)]*)\)", re.IGNORECASE)
_META_SIZE_RE = re.compile(r"\bRFC822\.SIZE\s+(\d+)", re.IGNORECASE)

#: Запрос заголовков для списка/поиска.
SUMMARY_FETCH_QUERY = (
    "(UID FLAGS RFC822.SIZE "
    "BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)])"
)

#: Запрос тела письма.
MESSAGE_FETCH_QUERY = "(RFC822.SIZE BODY.PEEK[])"

#: Запрос заголовков для ответа (``reply_to_uid``).
REPLY_FETCH_QUERY = (
    "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES SUBJECT)])"
)

#: Размер порции UID FETCH.
FETCH_CHUNK = 25


def normalize_uid(value: Any) -> str:
    """Проверить UID (только цифры) и вернуть строку."""
    if isinstance(value, bool):
        raise MailUsageError("uid: ожидается числовой идентификатор письма")
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise MailUsageError("uid: ожидается числовой идентификатор письма")
    if not text or not _UID_RE.fullmatch(text):
        raise MailUsageError("uid: ожидается числовой идентификатор письма")
    return text


def validate_folder_name(folder: Any, *, label: str = "folder") -> str:
    """Проверить имя папки IMAP (без кавычек, ``:``, CR/LF, NUL)."""
    if not isinstance(folder, str) or not folder.strip():
        raise MailUsageError(f"{label}: ожидается непустая строка")
    if any(ch in folder for ch in ('"', "\\", ":", "\r", "\n", "\x00")):
        raise MailUsageError(
            f"{label}: недопустимые символы в имени папки (кавычки, обратный слэш, двоеточие, перевод строки или NUL)"
        )
    return folder


def quote_folder(folder: str) -> str:
    """Имя папки в MUTF-7 в двойных кавычках для IMAP-команды."""
    return '"' + encode_mutf7(folder) + '"'


def imap_date(value: Any) -> str:
    """ISO-дата ``YYYY-MM-DD`` → IMAP-дата ``DD-Mon-YYYY`` (англ. месяцы)."""
    if not isinstance(value, str):
        raise MailUsageError("дата: ожидается формат YYYY-MM-DD")
    text = value.strip()
    match = _ISO_DATE_RE.fullmatch(text)
    if not match:
        raise MailUsageError("дата: ожидается формат YYYY-MM-DD")
    year, month, day = (int(match.group(i)) for i in (1, 2, 3))
    try:
        _dt.date(year, month, day)
    except ValueError:
        raise MailUsageError("дата: некорректная календарная дата") from None
    return f"{day:02d}-{MONTHS[month - 1]}-{year:04d}"


def _search_value(value: Any, *, label: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MailUsageError(f"{label}: ожидается строка")
    text = value.strip()
    if not text:
        return None
    if len(text) > 500:
        raise MailUsageError(f"{label}: строка длиннее 500 символов")
    if (
        '"' in text
        or "\\" in text
        or "\r" in text
        or "\n" in text
        or "\x00" in text
    ):
        raise MailUsageError(
            f"{label}: недопустимые символы (кавычки, обратный слэш, перевод строки или NUL)"
        )
    return text


def build_search_criteria(
    *,
    text: Optional[str] = None,
    from_: Optional[str] = None,
    to: Optional[str] = None,
    subject: Optional[str] = None,
    since: Optional[str] = None,
    before: Optional[str] = None,
    unread: bool = False,
    flagged: bool = False,
) -> list[str]:
    """Собрать и проверить токены IMAP SEARCH (по умолчанию ``ALL``)."""
    if not isinstance(unread, bool):
        raise MailUsageError("unread: ожидается логическое значение")
    if not isinstance(flagged, bool):
        raise MailUsageError("flagged: ожидается логическое значение")
    tokens: list[str] = []
    text_value = _search_value(text, label="text")
    if text_value:
        tokens.append(f'TEXT "{text_value}"')
    from_value = _search_value(from_, label="from")
    if from_value:
        tokens.append(f'FROM "{from_value}"')
    to_value = _search_value(to, label="to")
    if to_value:
        tokens.append(f'TO "{to_value}"')
    subject_value = _search_value(subject, label="subject")
    if subject_value:
        tokens.append(f'SUBJECT "{subject_value}"')
    if since is not None and str(since).strip() != "":
        tokens.append(f"SINCE {imap_date(since)}")
    if before is not None and str(before).strip() != "":
        tokens.append(f"BEFORE {imap_date(before)}")
    if unread:
        tokens.append("UNSEEN")
    if flagged:
        tokens.append("FLAGGED")
    if not tokens:
        tokens.append("ALL")
    return tokens


def validate_search_tokens(criteria: Any) -> list[str]:
    """Проверить токены IMAP SEARCH (``FROM "…"``, ``SINCE DD-Mon-YYYY`` и т.п.)."""
    if isinstance(criteria, str):
        raw_items: Sequence[Any] = (criteria,)
    elif isinstance(criteria, (list, tuple)):
        raw_items = criteria
    else:
        raise MailUsageError("критерий поиска: ожидается список токенов")
    tokens: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            raise MailUsageError("критерий поиска: ожидается строка")
        token = item.strip()
        if not token:
            continue
        if "\r" in token or "\n" in token or "\x00" in token or "\\" in token:
            raise MailUsageError(
                "критерий поиска: недопустимые символы (обратный слэш, перевод строки или NUL)"
            )
        upper = token.upper()
        if upper in ("ALL", "UNSEEN", "FLAGGED"):
            tokens.append(upper)
            continue
        match = _SEARCH_TEXT_RE.fullmatch(token)
        if match:
            tokens.append(f'{match.group(1).upper()} "{match.group(2)}"')
            continue
        date_match = re.fullmatch(r"(SINCE|BEFORE)\s+(.+)", token, re.IGNORECASE)
        if date_match:
            op = date_match.group(1).upper()
            value = date_match.group(2).strip()
            parsed = _IMAP_DATE_RE.fullmatch(value)
            if not parsed:
                raise MailUsageError("критерий поиска: некорректная дата")
            day = int(parsed.group(1))
            month_name = parsed.group(2).upper()
            year = int(parsed.group(3))
            month = _MONTH_LOOKUP.get(month_name)
            if month is None:
                raise MailUsageError("критерий поиска: некорректная дата")
            try:
                _dt.date(year, month, day)
            except ValueError:
                raise MailUsageError("критерий поиска: некорректная дата") from None
            tokens.append(f"{op} {day:02d}-{MONTHS[month - 1]}-{year:04d}")
            continue
        raise MailUsageError(f"критерий поиска: недопустимый критерий {token[:40]}")
    if not tokens:
        tokens.append("ALL")
    return tokens


def _norm_typ(typ: Any) -> str:
    if isinstance(typ, (bytes, bytearray)):
        return bytes(typ).decode("ascii", errors="replace").strip().upper()
    return str(typ or "").strip().upper()


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _unquote_imap(token: str) -> str:
    text = token.strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    return re.sub(r"\\(.)", r"\1", text)


def _parse_meta(meta: str) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    uid_match = _META_UID_RE.search(meta)
    if uid_match:
        parsed["uid"] = uid_match.group(1)
    flags_match = _META_FLAGS_RE.search(meta)
    if flags_match:
        parsed["flags"] = [f for f in flags_match.group(1).split() if f]
    size_match = _META_SIZE_RE.search(meta)
    if size_match:
        parsed["size"] = int(size_match.group(1))
    return parsed


def parse_capabilities(result: Any) -> set[str]:
    """Разобрать ответ ``capability()`` в множество токенов (верхний регистр).

    ``data`` может быть ``list[bytes]`` / ``list[str]`` / ``bytes`` / ``str``;
    при ошибке или некорректном ответе возвращается пустое множество.
    """
    caps: set[str] = set()
    if not isinstance(result, (tuple, list)) or len(result) < 2:
        return caps
    typ, data = result[0], result[1]
    if _norm_typ(typ) != "OK":
        return caps
    def add_item(item: Any) -> None:
        if item is None:
            return
        if isinstance(item, (list, tuple)):
            for sub in item:
                add_item(sub)
            return
        if isinstance(item, (bytes, bytearray)):
            text = bytes(item).decode("ascii", errors="ignore")
        elif isinstance(item, str):
            text = item
        else:
            return
        for token in text.replace("[", " ").replace("]", " ").split():
            cleaned = token.strip().upper()
            if cleaned:
                caps.add(cleaned)

    add_item(data)
    return caps


def _parse_search_uids(data: Any) -> list[str]:
    text_parts: list[str] = []
    if data is None:
        return []
    if isinstance(data, (bytes, bytearray, str)):
        data = [data]
    for item in data:
        if item is None:
            continue
        text_parts.append(_to_text(item))
    tokens: list[str] = []
    for token in " ".join(text_parts).split():
        if _UID_RE.fullmatch(token) and token not in tokens:
            tokens.append(token)
    return tokens


def _header_summary(header_bytes: bytes) -> dict[str, Any]:
    if not header_bytes:
        return {
            "date": "",
            "from": "",
            "to": "",
            "subject": "",
            "message_id": "",
        }
    try:
        msg = email.message_from_bytes(header_bytes)
    except Exception:  # noqa: BLE001 — битые заголовки не роняют список
        msg = None
    if msg is None:
        return {
            "date": "",
            "from": "",
            "to": "",
            "subject": "",
            "message_id": "",
        }
    return {
        "date": decode_header_value(msg.get("Date") or ""),
        "from": decode_header_value(msg.get("From") or ""),
        "to": decode_header_value(msg.get("To") or ""),
        "subject": decode_header_value(msg.get("Subject") or ""),
        "message_id": str(msg.get("Message-ID") or "").strip(),
    }


class MailImap:
    """IMAP-клиент одного аккаунта; контекстный менеджер с ``logout``."""

    def __init__(
        self,
        account: Any,
        *,
        timeout: float = 20.0,
        ssl_context: Optional[ssl.SSLContext] = None,
        factory: Optional[Any] = None,
    ) -> None:
        self.account = account
        self._timeout = timeout
        self._ssl_context = ssl_context
        self._factory = factory
        self._conn: Any = None

    # ── соединение ────────────────────────────────────────────────

    def _connect(self) -> Any:
        ctx = self._ssl_context
        if ctx is None:
            ctx = ssl.create_default_context()
        factory = self._factory
        try:
            if factory is not None:
                conn = factory(
                    self.account.imap_host,
                    self.account.imap_port,
                    ssl_context=ctx,
                    timeout=self._timeout,
                )
            else:
                conn = imaplib.IMAP4_SSL(
                    self.account.imap_host,
                    self.account.imap_port,
                    ssl_context=ctx,
                    timeout=self._timeout,
                )
        except Exception as exc:  # noqa: BLE001 — сеть/SSL/таймаут
            log.warning(
                "mail imap connect failed account=%s error=%s",
                self.account.name,
                type(exc).__name__,
            )
            raise MailRuntimeError(
                f"IMAP: не удалось подключиться к серверу (аккаунт {self.account.name})"
            ) from None
        try:
            conn.login(self.account.login, self.account.password)
        except Exception as exc:  # noqa: BLE001 — отказ входа без ответа сервера
            log.warning(
                "mail imap login failed account=%s error=%s",
                self.account.name,
                type(exc).__name__,
            )
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
            raise MailRuntimeError(
                f"IMAP: не удалось войти в аккаунт {self.account.name}"
            ) from None
        self._conn = conn
        return conn

    def __enter__(self) -> "MailImap":
        if self._conn is None:
            self._connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001 — best-effort
                pass
        return False

    def _require_conn(self) -> Any:
        if self._conn is None:
            raise MailRuntimeError("IMAP: нет соединения")
        return self._conn

    def _guard(self, label: str, func: Any) -> Any:
        try:
            return func()
        except (MailUsageError, MailRuntimeError):
            raise
        except Exception as exc:  # noqa: BLE001 — imaplib/OSError/SSL/таймаут
            log.warning(
                "mail imap %s failed account=%s error=%s",
                label,
                self.account.name,
                type(exc).__name__,
            )
            raise MailRuntimeError(
                f"IMAP: операция не удалась (аккаунт {self.account.name})"
            ) from None

    def _select(self, conn: Any, folder: Any, *, readonly: bool) -> str:
        folder_name = validate_folder_name(folder)
        typ, _data = conn.select(quote_folder(folder_name), readonly=readonly)
        if _norm_typ(typ) != "OK":
            raise MailUsageError(f"папка не найдена: {folder_name}")
        return folder_name

    # ── операции чтения ───────────────────────────────────────────

    def list_folders(self) -> list[dict[str, Any]]:
        """Список папок: ``[{name, raw, flags, separator}]``."""

        def run() -> list[dict[str, Any]]:
            conn = self._require_conn()
            typ, data = conn.list()
            if _norm_typ(typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось получить список папок")
            folders: list[dict[str, Any]] = []
            for item in data or ():
                if isinstance(item, tuple):
                    item = item[0] if item else b""
                line = _to_text(item).strip()
                if not line:
                    continue
                match = _LIST_RE.match(line)
                if not match:
                    continue
                flags = [f for f in match.group("flags").split() if f]
                sep_token = match.group("sep")
                separator = "" if sep_token.upper() == "NIL" else _unquote_imap(sep_token)
                name_token = match.group("name").strip()
                if (
                    len(name_token) >= 2
                    and name_token.startswith('"')
                    and name_token.endswith('"')
                ):
                    raw_name = _unquote_imap(name_token)
                else:
                    raw_name = name_token
                folders.append(
                    {
                        "name": decode_mutf7(raw_name),
                        "raw": raw_name,
                        "flags": flags,
                        "separator": separator,
                    }
                )
            return folders

        return self._guard("list_folders", run)

    def _fetch_summaries(self, conn: Any, uids: Sequence[str]) -> list[dict[str, Any]]:
        if not uids:
            return []
        entries: dict[str, dict[str, Any]] = {}
        for start in range(0, len(uids), FETCH_CHUNK):
            chunk = list(uids[start : start + FETCH_CHUNK])
            typ, data = conn.uid("FETCH", ",".join(chunk), SUMMARY_FETCH_QUERY)
            if _norm_typ(typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось получить список писем")
            for item in data or ():
                header_bytes = b""
                if isinstance(item, tuple):
                    if not item:
                        continue
                    meta = _parse_meta(_to_text(item[0]))
                    if len(item) >= 2 and item[1] is not None:
                        raw_literal = item[1]
                        if isinstance(raw_literal, str):
                            header_bytes = raw_literal.encode("utf-8", errors="replace")
                        else:
                            header_bytes = bytes(raw_literal)
                else:
                    if item is None:
                        continue
                    meta = _parse_meta(_to_text(item))
                uid = meta.get("uid")
                if not uid and len(chunk) == 1:
                    uid = chunk[0]
                if not uid:
                    continue
                existing = entries.get(uid)
                if existing is not None and existing.get("header_bytes") and not header_bytes:
                    continue
                entries[uid] = {
                    "uid": uid,
                    "flags": meta.get("flags", []),
                    "size": int(meta.get("size") or 0),
                    "header_bytes": header_bytes,
                }
        summaries: list[dict[str, Any]] = []
        for uid in uids:
            entry = entries.get(uid)
            if entry is None:
                continue
            header_bytes = entry.get("header_bytes") or b""
            summary = _header_summary(header_bytes)
            size = entry.get("size") or len(header_bytes)
            summaries.append(
                {
                    "uid": int(uid),
                    "date": summary["date"],
                    "from": summary["from"],
                    "to": summary["to"],
                    "subject": summary["subject"],
                    "message_id": summary["message_id"],
                    "flags": list(entry.get("flags") or []),
                    "size": int(size),
                }
            )
        return summaries

    def list_messages(
        self, folder: str, limit: int, unread_only: bool = False
    ) -> list[dict[str, Any]]:
        """Последние ``limit`` писем папки, новые первыми (без ``\\Seen``)."""

        def run() -> list[dict[str, Any]]:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise MailUsageError("limit: ожидается целое число больше 0")
            if not isinstance(unread_only, bool):
                raise MailUsageError("unread_only: ожидается логическое значение")
            conn = self._require_conn()
            folder_name = self._select(conn, folder, readonly=True)
            criterion = "UNSEEN" if unread_only else "ALL"
            typ, data = conn.uid("SEARCH", None, criterion)
            if _norm_typ(typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось выполнить поиск писем")
            uids = _parse_search_uids(data)
            if not uids:
                return []
            selected = list(reversed(uids[-limit:]))
            return self._fetch_summaries(conn, selected)

        return self._guard("list_messages", run)

    def search_messages(
        self, folder: str, criteria: Any, limit: int
    ) -> list[dict[str, Any]]:
        """Поиск писем (новые первыми), без ``\\Seen``."""

        def run() -> list[dict[str, Any]]:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise MailUsageError("limit: ожидается целое число больше 0")
            tokens = validate_search_tokens(criteria)
            conn = self._require_conn()
            self._select(conn, folder, readonly=True)
            typ, data = conn.uid("SEARCH", None, *tokens)
            if _norm_typ(typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось выполнить поиск писем")
            uids = _parse_search_uids(data)
            if not uids:
                return []
            selected = list(reversed(uids[-limit:]))
            return self._fetch_summaries(conn, selected)

        return self._guard("search_messages", run)

    def fetch_message(self, folder: str, uid: Any, max_bytes: int) -> bytes:
        """Сырое письмо ``BODY.PEEK[]``; больше лимита — ``MailRuntimeError``."""
        uid_text = normalize_uid(uid)

        def run() -> bytes:
            if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
                raise MailUsageError("лимит размера письма задан неверно")
            conn = self._require_conn()
            folder_name = self._select(conn, folder, readonly=True)
            typ, data = conn.uid("FETCH", uid_text, MESSAGE_FETCH_QUERY)
            if _norm_typ(typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось получить письмо")
            literal: Optional[bytes] = None
            size: Optional[int] = None
            for item in data or ():
                if isinstance(item, tuple) and len(item) >= 2:
                    meta = _parse_meta(_to_text(item[0]))
                    if meta.get("size") is not None:
                        size = int(meta["size"])
                    raw_body = item[1]
                    if isinstance(raw_body, str):
                        literal = raw_body.encode("utf-8", errors="replace")
                    elif raw_body is not None:
                        literal = bytes(raw_body)
                    else:
                        literal = b""
                elif item is not None:
                    meta = _parse_meta(_to_text(item))
                    if meta.get("size") is not None and size is None:
                        size = int(meta["size"])
            if literal is None:
                raise MailUsageError(f"письмо не найдено: uid={uid_text} в папке {folder_name}")
            if size is not None and size > max_bytes:
                raise MailRuntimeError("письмо больше лимита mail.max_message_bytes")
            if len(literal) > max_bytes:
                raise MailRuntimeError("письмо больше лимита mail.max_message_bytes")
            return literal

        return self._guard("fetch_message", run)

    def fetch_headers(self, folder: str, uid: Any) -> bytes:
        """Заголовки письма (``MESSAGE-ID REFERENCES SUBJECT``) без ``\\Seen``."""
        uid_text = normalize_uid(uid)

        def run() -> bytes:
            conn = self._require_conn()
            folder_name = self._select(conn, folder, readonly=True)
            typ, data = conn.uid("FETCH", uid_text, REPLY_FETCH_QUERY)
            if _norm_typ(typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось получить заголовки письма")
            literal: Optional[bytes] = None
            for item in data or ():
                if isinstance(item, tuple) and len(item) >= 2:
                    raw_headers = item[1]
                    if isinstance(raw_headers, str):
                        literal = raw_headers.encode("utf-8", errors="replace")
                    elif raw_headers is not None:
                        literal = bytes(raw_headers)
                    else:
                        literal = b""
                    break
            if literal is None:
                raise MailUsageError(f"письмо не найдено: uid={uid_text} в папке {folder_name}")
            return literal

        return self._guard("fetch_headers", run)

    # ── явные операции записи ─────────────────────────────────────

    def set_flag(self, folder: str, uid: Any, flag: str) -> bool:
        """Поставить/снять ``\\Seen``/``\\Flagged`` (SELECT readonly=False)."""
        uid_text = normalize_uid(uid)
        if not isinstance(flag, str) or flag not in FLAG_OPS:
            raise MailUsageError("flag должен быть seen|unseen|flagged|unflagged")
        op, imap_flag = FLAG_OPS[flag]

        def run() -> bool:
            conn = self._require_conn()
            self._select(conn, folder, readonly=False)
            typ, _data = conn.uid("STORE", uid_text, f"{op}FLAGS", f"({imap_flag})")
            if _norm_typ(typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось изменить флаги письма")
            return True

        return self._guard("set_flag", run)

    @staticmethod
    def _capabilities(conn: Any) -> set[str]:
        """Безопасно получить capabilities соединения (пусто при ошибке)."""
        try:
            result = conn.capability()
        except Exception:  # noqa: BLE001 — нет/ошибка CAPABILITY → без возможностей
            return set()
        return parse_capabilities(result)

    @staticmethod
    def _is_missing_folder_response(data: Any) -> bool:
        """Похож ли ответ NO на отсутствие целевой папки."""
        texts: list[str] = []
        if isinstance(data, (bytes, bytearray, str)):
            data = [data]
        if isinstance(data, (list, tuple)):
            for item in data:
                if item is None:
                    continue
                if isinstance(item, (bytes, bytearray)):
                    texts.append(bytes(item).decode("ascii", errors="ignore"))
                else:
                    texts.append(str(item))
        haystack = " ".join(texts).casefold()
        markers = (
            "trycreate",
            "no such mailbox",
            "no such folder",
            "mailbox does not exist",
            "mailbox doesn't exist",
            "folder does not exist",
            "folder doesn't exist",
            "does not exist",
            "doesn't exist",
            "not found",
            "nonexistent",
            "non-existent",
            "нет такой папки",
            "папка не найдена",
            "папки не существует",
        )
        return any(marker in haystack for marker in markers)

    def move(self, folder: str, uid: Any, target: str) -> bool:
        """Безопасно переместить письмо: MOVE (RFC 6851) или UIDPLUS (RFC 4315).

        Никогда не используется папочный ``EXPUNGE`` (он удалил бы чужие
        письма с флагом ``\\Deleted``). Без ``MOVE``/``UIDPLUS`` перенос
        отклоняется без каких-либо изменений.
        """
        uid_text = normalize_uid(uid)
        target_name = validate_folder_name(target, label="target")

        def run() -> bool:
            conn = self._require_conn()
            caps = self._capabilities(conn)
            has_move = "MOVE" in caps
            has_uidplus = "UIDPLUS" in caps
            if not has_move and not has_uidplus:
                raise MailRuntimeError(
                    "IMAP: сервер не поддерживает безопасный перенос (MOVE/UIDPLUS)"
                )
            self._select(conn, folder, readonly=False)
            quoted_target = quote_folder(target_name)
            if has_move:
                move_typ, move_data = conn.uid(
                    "MOVE", uid_text, quoted_target
                )
                if _norm_typ(move_typ) == "OK":
                    return True
                if self._is_missing_folder_response(move_data):
                    raise MailUsageError(f"папка не найдена: {target_name}")
                raise MailRuntimeError("IMAP: не удалось переместить письмо")
            # UIDPLUS: COPY → STORE +FLAGS (\Deleted) → UID EXPUNGE <uid>
            copy_typ, copy_data = conn.uid(
                "COPY", uid_text, quoted_target
            )
            if _norm_typ(copy_typ) != "OK":
                if self._is_missing_folder_response(copy_data):
                    raise MailUsageError(f"папка не найдена: {target_name}")
                raise MailRuntimeError("IMAP: не удалось переместить письмо")
            store_typ, _store_data = conn.uid(
                "STORE", uid_text, "+FLAGS", "(\\Deleted)"
            )
            if _norm_typ(store_typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось переместить письмо")
            expunge_typ, _expunge_data = conn.uid("EXPUNGE", uid_text)
            if _norm_typ(expunge_typ) != "OK":
                raise MailRuntimeError("IMAP: не удалось переместить письмо")
            return True

        return self._guard("move", run)


__all__ = [
    "FETCH_CHUNK",
    "FLAG_OPS",
    "MONTHS",
    "MailImap",
    "build_search_criteria",
    "imap_date",
    "normalize_uid",
    "parse_capabilities",
    "quote_folder",
    "validate_folder_name",
    "validate_search_tokens",
]

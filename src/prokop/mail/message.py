"""Работа с письмом: MUTF-7, заголовки, текст, вложения, исходящие письма.

Только stdlib ``email``/``base64``/``mimetypes`` и существующий
:func:`prokop.web.html_text.extract_text`. Никаких сетевых вызовов и
секретов: функции чистые и пригодны для прямого тестирования.
"""

from __future__ import annotations

import base64
import email
import email.header
import email.utils
import mimetypes
import os
import re
from dataclasses import dataclass, field
from email.message import EmailMessage, Message
from typing import Any, Iterable, Mapping, Optional

from prokop.mail.config import MailUsageError
from prokop.web.html_text import extract_text

#: Предел длины имени вложения (символы).
MAX_ATTACHMENT_NAME = 120

#: Имя по умолчанию для пустого/недопустимого имени вложения.
DEFAULT_ATTACHMENT_NAME = "attachment.bin"

#: Резервные имена Windows (без учёта регистра и расширения).
_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)

_FORBIDDEN_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def encode_mutf7(text: str) -> str:
    """Закодировать имя папки IMAP в modified UTF-7 (RFC 3501)."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    out: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if not buffer:
            return
        raw = "".join(buffer).encode("utf-16-be")
        payload = base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
        out.append("&" + payload + "-")
        buffer.clear()

    for ch in text:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buffer.append(ch)
    flush()
    return "".join(out)


def decode_mutf7(text: str) -> str:
    """Декодировать modified UTF-7 (терпимо к ``/`` и пропущенному ``=``)."""
    if text is None:
        return ""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("ascii", errors="replace")
    if not isinstance(text, str):
        text = str(text)
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch != "&":
            out.append(ch)
            index += 1
            continue
        end = text.find("-", index + 1)
        if end == -1:
            out.append(ch)
            index += 1
            continue
        chunk = text[index + 1 : end]
        if chunk == "":
            out.append("&")
            index = end + 1
            continue
        payload = chunk.replace(",", "/")
        if not re.fullmatch(r"[A-Za-z0-9+/=]+", payload):
            out.append(text[index : end + 1])
            index = end + 1
            continue
        padding = "=" * (-len(payload) % 4)
        try:
            raw = base64.b64decode(payload + padding)
            decoded = raw.decode("utf-16-be")
        except Exception:  # noqa: BLE001 — терпимость к битому MUTF-7
            out.append(text[index : end + 1])
        else:
            if not decoded:
                out.append(text[index : end + 1])
            else:
                out.append(decoded)
        index = end + 1
    return "".join(out)


def decode_header_value(value: Any) -> str:
    """Декодировать значение заголовка письма (RFC 2047) с фолбэками."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            value = bytes(value).decode("latin-1", errors="replace")
    text = str(value)
    try:
        chunks = email.header.decode_header(text)
    except Exception:  # noqa: BLE001 — битый заголовок не роняет разбор
        return text.strip()
    out: list[str] = []
    for chunk, charset in chunks:
        if isinstance(chunk, (bytes, bytearray)):
            raw = bytes(chunk)
            encoding = charset or "utf-8"
            try:
                out.append(raw.decode(encoding, errors="replace"))
            except (LookupError, TypeError):
                out.append(raw.decode("utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out).strip()


def _decode_part_bytes(data: Any, charset: Optional[str]) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    raw = bytes(data)
    encoding = (charset or "").strip() or "utf-8"
    try:
        return raw.decode(encoding, errors="replace")
    except (LookupError, TypeError):
        return raw.decode("utf-8", errors="replace")


def _part_raw_bytes(part: Message) -> bytes:
    try:
        payload = part.get_payload(decode=True)
    except Exception:  # noqa: BLE001
        payload = None
    if payload is None:
        try:
            raw = part.get_payload()
        except Exception:  # noqa: BLE001
            raw = None
        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw)
        if isinstance(raw, str):
            return raw.encode("utf-8", errors="replace")
        return b""
    if isinstance(payload, str):
        return payload.encode("utf-8", errors="replace")
    return bytes(payload)


def _part_text(part: Message) -> str:
    raw = _part_raw_bytes(part)
    charset = None
    try:
        charset = part.get_content_charset()
    except Exception:  # noqa: BLE001
        charset = None
    return _decode_part_bytes(raw, charset)


def _is_attachment_part(part: Message) -> bool:
    try:
        disposition = (part.get_content_disposition() or "").lower()
    except Exception:  # noqa: BLE001
        disposition = ""
    if disposition == "attachment":
        return True
    try:
        filename = part.get_filename()
    except Exception:  # noqa: BLE001
        filename = None
    return bool(filename)


def extract_body_text(msg: Message) -> str:
    """Текст письма: ``text/plain`` приоритетно, иначе HTML → текст.

    Вложения (``Content-Disposition: attachment`` или с именем файла)
    пропускаются. Кодировка части — заявленная или utf-8 с заменой
    невалидных байтов. HTML очищается :func:`extract_text` (без тегов
    ``script/style`` и т.п.).
    """
    if msg is None:
        return ""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        iterator = msg.walk()
    else:
        iterator = iter((msg,))
    for part in iterator:
        if part.is_multipart():
            continue
        if _is_attachment_part(part):
            continue
        ctype = (part.get_content_type() or "text/plain").lower()
        if ctype == "text/plain":
            plain_parts.append(_part_text(part))
        elif ctype == "text/html":
            html_parts.append(_part_text(part))
    plain_text = "\n\n".join(part.strip() for part in plain_parts if part and part.strip())
    if plain_text:
        return plain_text
    for html in html_parts:
        if not html or not html.strip():
            continue
        try:
            extracted = extract_text(html, max_chars=10_000_000)
        except Exception:  # noqa: BLE001 — битый HTML не роняет чтение
            continue
        if extracted.text and extracted.text.strip():
            return extracted.text
    return ""


@dataclass(frozen=True)
class Attachment:
    """Вложение письма: имя, тип, размер и байты."""

    filename: str
    content_type: str
    size: int
    data: bytes = field(default=b"", repr=False, compare=False)

    def public(self) -> dict[str, Any]:
        """Публичное описание без содержимого."""
        return {
            "filename": self.filename,
            "content_type": self.content_type,
            "size": self.size,
        }


def list_attachments(msg: Message) -> list[Attachment]:
    """Список вложений письма с безопасными именами и байтами."""
    if msg is None:
        return []
    result: list[Attachment] = []
    parts: Iterable[Message] = msg.walk() if msg.is_multipart() else (msg,)
    for part in parts:
        if part.is_multipart():
            continue
        try:
            disposition = (part.get_content_disposition() or "").lower()
        except Exception:  # noqa: BLE001
            disposition = ""
        try:
            raw_name = part.get_filename()
        except Exception:  # noqa: BLE001
            raw_name = None
        if disposition != "attachment" and not raw_name:
            continue
        name = decode_header_value(raw_name) if raw_name else ""
        data = _part_raw_bytes(part)
        content_type = (part.get_content_type() or "application/octet-stream").lower()
        result.append(
            Attachment(
                filename=safe_attachment_name(name),
                content_type=content_type,
                size=len(data),
                data=data,
            )
        )
    return result


def safe_attachment_name(name: Any) -> str:
    """Безопасное имя файла вложения (basename, без запрещённых символов)."""
    if name is None:
        return DEFAULT_ATTACHMENT_NAME
    if not isinstance(name, str):
        name = str(name)
    candidate = re.split(r"[\\/]", name)[-1].strip()
    candidate = _FORBIDDEN_NAME_CHARS.sub("_", candidate)
    candidate = candidate.rstrip(" .")
    if candidate in ("", ".", ".."):
        return DEFAULT_ATTACHMENT_NAME
    stem = candidate.split(".", 1)[0].strip().upper()
    if stem in _WINDOWS_RESERVED:
        candidate = "_" + candidate
    if len(candidate) > MAX_ATTACHMENT_NAME:
        root, ext = os.path.splitext(candidate)
        if len(ext) > 20:
            ext = ""
        candidate = root[: MAX_ATTACHMENT_NAME - len(ext)] + ext
        candidate = candidate.rstrip(" .")
    if not candidate:
        return DEFAULT_ATTACHMENT_NAME
    return candidate


def validate_header_value(value: Any, name: str = "value") -> str:
    """Проверить однострочное значение заголовка (без CR/LF/NUL)."""
    if not isinstance(value, str):
        raise MailUsageError(f"{name}: ожидается строка")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise MailUsageError(
            f"{name}: недопустимые символы (перевод строки или NUL)"
        )
    return value.strip()


def validate_address_list(value: Any) -> list[str]:
    """Проверить и нормализовать адреса (строка или список строк)."""
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = []
        for item in value:
            if not isinstance(item, str):
                raise MailUsageError("адрес: ожидается строка")
            raw_items.append(item)
    else:
        raise MailUsageError("адрес: ожидается строка или список строк")
    if not any(item.strip() for item in raw_items):
        return []
    for raw in raw_items:
        if "\r" in raw or "\n" in raw or "\x00" in raw:
            raise MailUsageError(
                "адрес: недопустимые символы (перевод строки или NUL)"
            )
    pairs = email.utils.getaddresses(raw_items)
    addresses: list[str] = []
    for display, addr in pairs:
        addr_text = (addr or "").strip()
        if not addr_text:
            continue
        if (
            "@" not in addr_text
            or addr_text.startswith("@")
            or addr_text.endswith("@")
            or any(ch.isspace() for ch in addr_text)
        ):
            raise MailUsageError("некорректный адрес электронной почты")
        display_text = (display or "").strip()
        if display_text:
            validate_header_value(display_text, "адрес")
            if display_text.isascii():
                addresses.append(email.utils.formataddr((display_text, addr_text)))
            elif any(ch in display_text for ch in '<>()@,;:"\\'):
                addresses.append(email.utils.formataddr((display_text, addr_text)))
            else:
                addresses.append(f"{display_text} <{addr_text}>")
        else:
            addresses.append(addr_text)
    if not addresses:
        raise MailUsageError("некорректный адрес электронной почты")
    return addresses


def build_outgoing_message(
    account: Any,
    *,
    to: Any,
    subject: Any,
    text: Any,
    cc: Any = "",
    bcc: Any = "",
    reply_headers: Optional[Mapping[str, Any]] = None,
    attachments: Iterable[Any] = (),
    message_id: Optional[str] = None,
) -> EmailMessage:
    """Собрать исходящее письмо ``EmailMessage`` из аккаунта и полей."""
    msg = EmailMessage()
    login = validate_header_value(getattr(account, "login", ""), "login")
    if not login:
        raise MailUsageError("login: не задан")
    from_name = validate_header_value(getattr(account, "from_name", "") or "", "from_name")
    msg["From"] = email.utils.formataddr((from_name, login)) if from_name else login

    to_list = validate_address_list(to)
    if not to_list:
        raise MailUsageError("to: не задан адрес получателя")
    msg["To"] = ", ".join(to_list)
    cc_list = validate_address_list(cc)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    bcc_list = validate_address_list(bcc)
    if bcc_list:
        msg["Bcc"] = ", ".join(bcc_list)

    subject_text = validate_header_value(subject, "subject")
    if not subject_text:
        raise MailUsageError("subject: не задан")
    msg["Subject"] = subject_text
    msg["Date"] = email.utils.formatdate(localtime=True)
    domain = login.rpartition("@")[2] or "prokop.local"
    if message_id:
        mid = validate_header_value(message_id, "message_id")
        if not mid:
            raise MailUsageError("message_id: не задан")
    else:
        mid = email.utils.make_msgid(domain=domain)
    msg["Message-ID"] = mid

    if reply_headers:
        raw_in_reply = (
            reply_headers.get("in_reply_to")
            or reply_headers.get("message_id")
            or ""
        )
        raw_refs = reply_headers.get("references") or ""
        in_reply = validate_header_value(str(raw_in_reply), "in_reply_to")
        refs = validate_header_value(str(raw_refs), "references")
        if in_reply:
            if not (in_reply.startswith("<") and in_reply.endswith(">")):
                in_reply = f"<{in_reply}>"
            msg["In-Reply-To"] = in_reply
            tokens = refs.split() if refs else []
            if in_reply not in tokens:
                tokens.append(in_reply)
            refs = " ".join(tokens)
        elif refs:
            refs = " ".join(refs.split())
        if refs:
            msg["References"] = refs

    if not isinstance(text, str):
        raise MailUsageError("text: ожидается строка")
    msg.set_content(text, subtype="plain", charset="utf-8")

    for item in attachments or ():
        if isinstance(item, (tuple, list)):
            values = list(item)
            name = values[0] if len(values) > 0 else ""
            data = values[1] if len(values) > 1 else b""
            ctype = values[2] if len(values) > 2 else None
        else:
            name = getattr(item, "filename", "")
            data = getattr(item, "data", b"")
            ctype = getattr(item, "content_type", None)
        if isinstance(data, str):
            data = data.encode("utf-8", errors="replace")
        if not isinstance(data, (bytes, bytearray)):
            raise MailUsageError("вложение: ожидаются байты")
        safe_name = safe_attachment_name(name)
        content_type = (
            str(ctype).strip()
            if ctype
            else (mimetypes.guess_type(safe_name)[0] or "application/octet-stream")
        )
        maintype, _, subtype = content_type.partition("/")
        if not maintype or not subtype:
            maintype, subtype = "application", "octet-stream"
        msg.add_attachment(
            bytes(data),
            maintype=maintype,
            subtype=subtype,
            filename=safe_name,
        )
    return msg


def parse_reply_headers(raw_bytes: Any) -> tuple[str, str, str]:
    """Разобрать ``Message-ID``/``References``/``Subject`` из сырых заголовков."""
    if raw_bytes is None:
        return ("", "", "")
    try:
        if isinstance(raw_bytes, (bytes, bytearray)):
            msg = email.message_from_bytes(bytes(raw_bytes))
        else:
            msg = email.message_from_string(str(raw_bytes))
    except Exception:  # noqa: BLE001 — битые байты не роняют разбор
        return ("", "", "")
    try:
        message_id = " ".join(str(msg.get("Message-ID") or "").split())
        references = " ".join(str(msg.get("References") or "").split())
        subject = decode_header_value(msg.get("Subject") or "")
    except Exception:  # noqa: BLE001
        return ("", "", "")
    return (message_id, references, subject)


__all__ = [
    "Attachment",
    "DEFAULT_ATTACHMENT_NAME",
    "MAX_ATTACHMENT_NAME",
    "build_outgoing_message",
    "decode_header_value",
    "decode_mutf7",
    "encode_mutf7",
    "extract_body_text",
    "list_attachments",
    "parse_reply_headers",
    "safe_attachment_name",
    "validate_address_list",
    "validate_header_value",
]

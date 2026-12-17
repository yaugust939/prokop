"""Адаптер платформы MAX поверх HTTP Bot API.

Официальная документация: https://dev.max.ru/docs-api
Схема OpenAPI: https://github.com/max-messenger/api-schema

Отличия от Telegram, учтённые здесь:

- база `platform-api2.max.ru`, авторизация заголовком `Authorization`
  (передача токена в query-параметрах больше не поддерживается);
- указатель длинного опроса — `marker`, а не числовое смещение;
- идентификатор сообщения (`mid`) — строка, а не число;
- адресация получателя: `chat_id` для чата или канала, `user_id` для
  пользователя; поддерживается явный префикс `user:<id>`;
- действие «набор текста» доступно только в групповых чатах;
- медиа загружается в два шага: `POST /uploads` выдаёт ссылку и токен,
  файл загружается по ссылке (multipart/form-data с boundary выставляет сам
  HTTP-клиент; ручной Content-Type без boundary ломает разбор), затем токен
  прикладывается к сообщению. Имя файла обрезается до 200 символов с
  сохранением расширения; отправка вложения повторяется с backoff, если
  платформа отвечает `attachment.not.ready` / `errors.process.attachment.file.not.processed`;
- входящее вложение приходит в `payload.url` (временная прямая ссылка) и
  `payload.token`; адаптер предпочитает URL и скачивает его только с хостов
  MAX/CDN (allowlist доменов), не отправляя токен бота на чужой хост;
- текст уходит с `"format": "markdown"`: MAX разбирает markdown на сервере
  в `body.markup` (`*italic*`, `**bold**`, `~~strike~~`, `++underline++`,
  `` `code` ``, `[text](url)`, `# heading`, `> quote`); неизвестные
  конструкции, таблицы и незакрытая разметка не дают ошибку — платформа
  возвращает обычный текст (`markup: null`).

Клиент `httpx` инжектируется — тесты подменяют транспорт и не выходят в сеть.
"""

from __future__ import annotations

import asyncio
import ipaddress
import mimetypes
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

import httpx

from prokop.gateway.adapters import (
    ChatInfo,
    ErrorCategory,
    FetchedAttachment,
    PlatformAdapter,
    SendError,
    SendResult,
    split_text,
)
from prokop.gateway.addressing import command_mentions_bot, has_mention
from prokop.gateway.events import Author, InboundEvent, MessageType, Source, SystemEvent
from prokop.logging_setup import get_logger

log = get_logger("gateway.max")

#: База Bot API MAX (вместо устаревшего platform-api.max.ru).
DEFAULT_BASE_URL = "https://platform-api2.max.ru"

#: Таймаут HTTP-клиента по умолчанию, секунд (больше длинного опроса).
DEFAULT_TIMEOUT = 60.0

#: Предел длины текста одного сообщения.
MAX_TEXT_LENGTH = 4000

#: Формат текста исходящих сообщений: MAX парсит markdown на сервере.
TEXT_FORMAT = "markdown"

#: Виды чатов платформы → вид чата события.
CHAT_KINDS: dict[str, str] = {
    "dialog": "dm",
    "chat": "group",
    "channel": "channel",
}

#: Действия контракта → действия платформы.
SENDER_ACTIONS: dict[str, str] = {
    "typing": "typing_on",
    "typing_on": "typing_on",
    "photo": "sending_photo",
    "image": "sending_photo",
    "video": "sending_video",
    "audio": "sending_audio",
    "file": "sending_file",
    "document": "sending_file",
}

#: Расширение файла → тип вложения платформы.
MEDIA_TYPES: dict[str, str] = {
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".gif": "image",
    ".tiff": "image",
    ".bmp": "image",
    ".heic": "image",
    ".mp4": "video",
    ".mov": "video",
    ".mkv": "video",
    ".webm": "video",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
}

#: Тип вложения платформы → тип сообщения события.
ATTACHMENT_TYPES: dict[str, MessageType] = {
    "image": MessageType.PHOTO,
    "video": MessageType.VIDEO,
    "audio": MessageType.AUDIO,
    "file": MessageType.DOCUMENT,
    "sticker": MessageType.STICKER,
}

#: Префикс получателя-пользователя (MAX различает чат и пользователя).
USER_PREFIX = "user:"

#: Лимит длины имени файла на платформе MAX (символов).
MAX_FILENAME_LIMIT = 200

#: Потолок размера скачиваемого входящего вложения (20 MiB).
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

#: Хосты MAX и CDN, на которые допустимо отправлять Authorization.
MAX_TOKEN_HOSTS = (
    "platform-api2.max.ru",
    "platform-api.max.ru",
    "max.ru",
    "oneme.ru",
    "okcdn.ru",
)

#: Расширение имени файла по MIME-типу вложения (по умолчанию ``bin``).
_ATTACHMENT_EXTENSIONS: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}

#: Задержки повторов отправки вложения, пока платформа обрабатывает файл.
DEFAULT_MEDIA_READY_DELAYS: tuple[float, ...] = (5.0, 15.0, 45.0, 90.0)

#: Признаки ответа платформы «вложение ещё не готово».
_ATTACHMENT_NOT_READY_MARKERS = (
    "attachment.not.ready",
    "errors.process.attachment.file.not.processed",
)


def error_category(status: int) -> ErrorCategory:
    """Категория ошибки контракта по коду ответа платформы."""
    if status == 401:
        return ErrorCategory.AUTH
    if status == 429:
        return ErrorCategory.RATE_LIMIT
    if status >= 500:
        return ErrorCategory.TRANSIENT
    if 400 <= status < 500:
        return ErrorCategory.INVALID
    return ErrorCategory.UNKNOWN


def host_allows_token(host: Optional[str]) -> bool:
    """True, если хост принадлежит MAX и может получить токен бота."""
    value = str(host or "").lower().strip(".")
    if not value:
        return False
    return any(
        value == domain or value.endswith("." + domain) for domain in MAX_TOKEN_HOSTS
    )


def _attachment_filename(path: str, content_type: Optional[str]) -> str:
    """Имя файла вложения: из пути URL, иначе ``attachment.<ext>`` по MIME."""
    name = PurePosixPath(unquote(path or "")).name.strip()
    if name and name not in (".", ".."):
        return name
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    extension = _ATTACHMENT_EXTENSIONS.get(mime, "bin")
    return f"attachment.{extension}"


def upload_type_for(path: str | Path) -> str:
    """Тип вложения платформы по расширению файла."""
    return MEDIA_TYPES.get(Path(path).suffix.lower(), "file")


def file_content_type(path: str | Path) -> str:
    """MIME-тип части multipart для файла (PDF → ``application/pdf``)."""
    guessed, _encoding = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def recipient_params(chat_id: str) -> dict[str, Any]:
    """Параметры адресации сообщения.

    Значение ``user:<id>`` уходит как ``user_id``, любое другое — как
    ``chat_id`` (именно его платформа присылает в событии).
    """
    value = str(chat_id or "").strip()
    if value.lower().startswith(USER_PREFIX):
        return {"user_id": _as_int(value[len(USER_PREFIX) :])}
    return {"chat_id": _as_int(value)}


def message_mid(message: Any) -> Optional[str]:
    """Идентификатор сообщения (строка) из объекта ``Message``."""
    if not isinstance(message, dict):
        return None
    body = message.get("body")
    if isinstance(body, dict) and body.get("mid") is not None:
        return str(body["mid"])
    return None


def _as_int(value: Any) -> Any:
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _detail(response: httpx.Response) -> str:
    body = _safe_json(response)
    return str(body.get("message") or body.get("code") or f"HTTP {response.status_code}")


def safe_filename(name: str) -> str:
    """Укоротить имя файла до лимита MAX (200 символов), сохраняя расширение."""
    value = (name or "file").strip() or "file"
    if len(value) <= MAX_FILENAME_LIMIT:
        return value
    suffix = Path(value).suffix
    keep = MAX_FILENAME_LIMIT - len(suffix)
    if keep <= 0:
        return value[:MAX_FILENAME_LIMIT]
    return f"{value[:keep]}{suffix}"


def _extract_token(body: dict[str, Any]) -> Optional[str]:
    """Токен вложения из ответа платформы.

    Формы ответа различаются по типу вложения: ``{"token": ...}`` (в том числе
    вместе с ``fileId``/``url``) и ``{"photos": {"photoIds": ...}}``, где
    ``photoIds`` — либо словарь с ``token``, либо словарь значений с токеном.
    """
    if not isinstance(body, dict):
        return None
    direct = body.get("token")
    if direct is not None and str(direct):
        return str(direct)
    photos = body.get("photos")
    if isinstance(photos, dict):
        ids = photos.get("photoIds")
        if isinstance(ids, dict):
            nested = ids.get("token")
            if nested is not None and str(nested):
                return str(nested)
            for value in ids.values():
                if isinstance(value, dict):
                    token = value.get("token")
                    if token is not None and str(token):
                        return str(token)
    return None


def _display_name(user: Any) -> str:
    """Отображаемое имя пользователя: ``name``, затем имя/фамилия, затем username."""
    if not isinstance(user, dict):
        return ""
    name = str(user.get("name") or "").strip()
    if name:
        return name
    parts = [user.get("first_name"), user.get("last_name")]
    full = " ".join(str(part) for part in parts if part).strip()
    return full or str(user.get("username") or "").strip()


def _username(user: Any) -> Optional[str]:
    """Никнейм пользователя платформы (``None``, если не задан)."""
    if not isinstance(user, dict):
        return None
    value = str(user.get("username") or "").strip()
    return value or None


def _timestamp_iso(value: Any) -> Optional[str]:
    """Отметка платформы (мс/сек/ISO) → ISO UTC или ``None``."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return value or None
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        return None
    if number > 1e11:
        number = number / 1000.0
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def resolve_chat_type(raw: Any, *, is_channel: bool = False) -> str:
    """Вид чата платформы → вид чата события.

    ``dialog`` → личный диалог, ``channel`` → канал, иное непустое значение
    (в том числе ``chat`` и неизвестное) → групповой чат. Пустое значение —
    канал при флаге ``is_channel``, иначе личный диалог.
    """
    value = str(raw or "").strip().lower()
    if not value:
        return "channel" if is_channel else "dm"
    if value == "dialog":
        return "dm"
    if value == "channel":
        return "channel"
    return "group"


class MaxAdapter(PlatformAdapter):
    """Адаптер мессенджера MAX (Bot API, длинный опрос)."""

    platform = "max"
    max_text_length = MAX_TEXT_LENGTH

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        client: Optional[httpx.AsyncClient] = None,
        media_ready_delays: Sequence[float] = DEFAULT_MEDIA_READY_DELAYS,
        sleep_fn: Optional[Callable[[float], Awaitable[Any]]] = None,
    ) -> None:
        if not token:
            raise ValueError("не задан токен бота MAX")
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client = client
        self._owns_client = client is None
        #: Сведения о боте после подключения.
        self.bot: dict[str, Any] = {}
        #: Указатель продолжения длинного опроса.
        self.marker: Optional[int] = None
        #: Задержки повторов отправки вложения, пока файл обрабатывается.
        self.media_ready_delays: tuple[float, ...] = tuple(
            max(float(delay), 0.0) for delay in media_ready_delays
        )
        #: Функция ожидания (инжектируется в тестах вместо реального сна).
        self.sleep_fn: Callable[[float], Awaitable[Any]] = sleep_fn or asyncio.sleep

    @property
    def cursor(self) -> Optional[int]:
        """Курсор опроса: указатель продолжения, полученный от платформы."""
        return self.marker

    # ── HTTP ──────────────────────────────────────────────────────

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": self.token}

    async def _call(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
    ) -> tuple[int, dict[str, Any]]:
        """Вызвать метод платформы. Сетевые ошибки пробрасываются наружу."""
        response = await self._http().request(
            method, self._url(path), params=params, json=json, headers=self._headers
        )
        return response.status_code, _safe_json(response)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Вызвать метод и вернуть результат контракта (без исключений)."""
        try:
            response = await self._http().request(
                method, self._url(path), params=params, json=json, headers=self._headers
            )
        except httpx.HTTPError as exc:
            return SendResult.failure(ErrorCategory.NETWORK, detail=str(exc))
        return self._to_result(response)

    @staticmethod
    def _to_result(response: httpx.Response) -> SendResult:
        if response.status_code != 200:
            return SendResult.failure(
                error_category(response.status_code), detail=_detail(response)
            )
        body = _safe_json(response)
        if body.get("success") is False:
            return SendResult.failure(
                ErrorCategory.UNKNOWN, detail=str(body.get("message") or "")
            )
        return SendResult.success(message_mid(body.get("message")))

    # ── контракт ──────────────────────────────────────────────────

    async def connect(self) -> None:
        """Проверить токен (``GET /me``)."""
        try:
            status, body = await self._call("GET", "me")
        except httpx.HTTPError as exc:
            raise SendError(f"MAX: подключение не удалось (сеть): {exc}") from exc

        if status != 200:
            category = error_category(status).value
            detail = body.get("message") or f"HTTP {status}"
            raise SendError(f"MAX: подключение не удалось ({category}): {detail}")

        self.bot = body

    async def disconnect(self) -> None:
        """Закрыть HTTP-клиент, если адаптер его создал."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: Optional[str] = None,
    ) -> SendResult:
        """Отправить текст, разбив его по лимиту платформы.

        Каждая часть уходит с ``"format": "markdown"``: MAX разбирает
        markdown на сервере в разметку сообщения, неизвестные конструкции
        деградируют в обычный текст без ошибки. Треды (темы) платформа в
        отправке не поддерживает, поэтому аргумента ``thread_id`` здесь нет:
        рантайм передаёт его только тем адаптерам, которые его принимают.
        """
        parts = split_text(text, self.max_text_length)
        if not parts:
            return SendResult.failure(ErrorCategory.INVALID, detail="пустой текст")

        params = recipient_params(chat_id)
        last_id: Optional[str] = None
        for index, part in enumerate(parts):
            payload: dict[str, Any] = {"text": part, "format": TEXT_FORMAT}
            if reply_to and index == 0:
                payload["link"] = {"type": "reply", "mid": str(reply_to)}
            result = await self._send("POST", "messages", params=params, json=payload)
            if not result.ok:
                return result
            last_id = result.message_id or last_id
        return SendResult.success(last_id)

    def set_cursor(self, cursor: Any) -> bool:
        """Восстановить сохранённый указатель опроса; ``False`` — не число."""
        try:
            self.marker = int(cursor)
        except (TypeError, ValueError):
            return False
        return True

    async def set_typing(self, chat_id: str, *, action: str = "typing") -> None:
        """Показать действие бота (только групповые чаты; сбой не поднимается)."""
        value = str(chat_id or "").strip()
        if value.lower().startswith(USER_PREFIX):
            log.debug("MAX: действие %s неприменимо к диалогу", action)
            return
        sender_action = SENDER_ACTIONS.get(str(action or "typing").lower(), "typing_on")
        await self._send(
            "POST", f"chats/{value}/actions", json={"action": sender_action}
        )

    async def chat_info(self, chat_id: str) -> ChatInfo:
        """Информация о чате; при сбое — минимальные сведения."""
        value = str(chat_id or "").strip()
        if value.lower().startswith(USER_PREFIX):
            return ChatInfo(chat_id=value[len(USER_PREFIX) :], kind="dm")

        try:
            status, body = await self._call("GET", f"chats/{value}")
        except httpx.HTTPError as exc:
            log.warning("MAX getChat: %s", exc)
            return ChatInfo(chat_id=value)

        if status != 200:
            log.warning("MAX getChat: %s", body.get("message") or status)
            return ChatInfo(chat_id=value)

        count = body.get("participants_count")
        return ChatInfo(
            chat_id=str(body.get("chat_id", value)),
            title=body.get("title"),
            kind=CHAT_KINDS.get(str(body.get("type") or ""), "dm"),
            member_count=count if isinstance(count, int) else None,
        )

    async def send_media(
        self,
        chat_id: str,
        path: str,
        *,
        caption: Optional[str] = None,
    ) -> SendResult:
        """Отправить файл: ссылка для загрузки → загрузка → вложение."""
        file_path = Path(path)
        if not file_path.is_file():
            return SendResult.failure(
                ErrorCategory.INVALID, detail=f"файл не найден: {path}"
            )

        media_type = upload_type_for(file_path)
        try:
            status, body = await self._call("POST", "uploads", params={"type": media_type})
        except httpx.HTTPError as exc:
            return SendResult.failure(ErrorCategory.NETWORK, detail=str(exc))

        upload_url = body.get("url")
        if status != 200 or not isinstance(upload_url, str) or not upload_url:
            return SendResult.failure(
                error_category(status),
                detail=str(body.get("message") or f"HTTP {status}"),
            )

        token = _extract_token(body)
        upload_name = safe_filename(file_path.name)
        part_type = file_content_type(file_path)
        try:
            with open(file_path, "rb") as handle:
                # Заголовок multipart/form-data с boundary выставляет сам
                # httpx: ручной «multipart/form-data» без boundary платформа
                # не разбирает. Тип части data — по MIME-типу файла.
                upload = await self._http().post(
                    upload_url,
                    files={"data": (upload_name, handle, part_type)},
                )
        except httpx.HTTPError as exc:
            return SendResult.failure(ErrorCategory.NETWORK, detail=str(exc))
        except OSError as exc:
            return SendResult.failure(ErrorCategory.INVALID, detail=str(exc))

        if upload.status_code != 200:
            return SendResult.failure(
                error_category(upload.status_code), detail=_detail(upload)
            )

        token = token or _extract_token(_safe_json(upload))
        if not token:
            return SendResult.failure(
                ErrorCategory.UNKNOWN, detail="платформа не вернула токен вложения"
            )

        attachment: dict[str, Any] = {
            "type": media_type,
            "payload": {"token": str(token)},
        }
        if caption:
            attachment["text"] = caption
        return await self._send_attachment(
            params=recipient_params(chat_id), attachment=attachment
        )

    @staticmethod
    def _attachment_not_ready(response: httpx.Response, body: dict[str, Any]) -> bool:
        """Ответ платформы означает, что вложение ещё обрабатывается."""
        pieces = [str(body.get("message") or ""), str(body.get("code") or "")]
        try:
            pieces.append(response.text[:4000])
        except Exception:  # noqa: BLE001 — тело недоступно, проверяем поля
            pass
        haystack = " ".join(pieces).lower()
        return any(marker in haystack for marker in _ATTACHMENT_NOT_READY_MARKERS)

    async def _send_attachment(
        self,
        *,
        params: dict[str, Any],
        attachment: dict[str, Any],
    ) -> SendResult:
        """Отправить сообщение с вложением, повтора при ``attachment.not.ready``."""
        payload = {"attachments": [attachment]}
        delays = self.media_ready_delays
        attempts = len(delays) + 1
        for attempt in range(attempts):
            try:
                response = await self._http().request(
                    "POST",
                    self._url("messages"),
                    params=params,
                    json=payload,
                    headers=self._headers,
                )
            except httpx.HTTPError as exc:
                return SendResult.failure(ErrorCategory.NETWORK, detail=str(exc))
            body = _safe_json(response)
            result = self._to_result(response)
            if result.ok:
                return result
            if not self._attachment_not_ready(response, body):
                return result
            if attempt < len(delays):
                await self.sleep_fn(delays[attempt])
        return SendResult.failure(
            ErrorCategory.TRANSIENT,
            detail="вложение не готово после повторов (attachment.not.ready)",
        )

    # ── входящие ──────────────────────────────────────────────────

    async def fetch_attachment(
        self, attachment: str
    ) -> Optional[FetchedAttachment]:
        """Скачать входящее вложение MAX по временному URL из Update.

        MAX присылает вложение как ``{"photo_id", "token", "url"}``: ``url`` —
        временная прямая ссылка, ``token`` без URL скачать нельзя. Токен
        бота уходит заголовком ``Authorization`` только на хосты MAX и его
        CDN (:data:`MAX_TOKEN_HOSTS`); чужой хост, литеральный IP, не-HTTP(S)
        схема, превышение :data:`MAX_ATTACHMENT_BYTES`, HTTP-ошибка или
        сетевой сбой дают ``None`` и предупреждение без токена и query URL.
        """
        value = str(attachment or "").strip()
        if not value:
            log.warning("MAX fetch_attachment: пустая ссылка вложения")
            return None
        try:
            parts = urlsplit(value)
        except ValueError:
            log.warning("MAX fetch_attachment: некорректная ссылка вложения")
            return None
        if parts.scheme not in ("http", "https"):
            log.warning(
                "MAX fetch_attachment: нужен URL вложения из Update "
                "(схема %r не поддерживается)",
                parts.scheme or "нет",
            )
            return None
        host = (parts.hostname or "").strip().lower()
        if not host:
            log.warning("MAX fetch_attachment: в ссылке вложения нет хоста")
            return None
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            log.warning("MAX fetch_attachment: литеральный IP запрещён")
            return None
        if not host_allows_token(host):
            log.warning("MAX fetch_attachment: хост %s не входит в домены MAX", host)
            return None

        headers = {"Authorization": self.token}
        try:
            async with self._http().stream("GET", value, headers=headers) as response:
                if response.status_code != 200:
                    log.warning(
                        "MAX fetch_attachment: скачивание с %s — HTTP %s",
                        host,
                        response.status_code,
                    )
                    return None
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > MAX_ATTACHMENT_BYTES:
                    log.warning(
                        "MAX fetch_attachment: вложение больше %s байт",
                        MAX_ATTACHMENT_BYTES,
                    )
                    return None
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > MAX_ATTACHMENT_BYTES:
                        log.warning(
                            "MAX fetch_attachment: вложение больше %s байт",
                            MAX_ATTACHMENT_BYTES,
                        )
                        return None
                content_type = response.headers.get("content-type")
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            log.warning("MAX fetch_attachment: сбой сети (%s)", type(exc).__name__)
            return None
        except Exception as exc:  # noqa: BLE001 — вложение не должно ронять ход
            log.warning("MAX fetch_attachment: сбой (%s)", type(exc).__name__)
            return None

        return FetchedAttachment(
            data=bytes(chunks),
            filename=_attachment_filename(parts.path, content_type),
            content_type=content_type,
        )

    async def get_updates(
        self,
        *,
        timeout: int = 25,
        limit: int = 100,
        types: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        """Забрать обновления длинным опросом (указатель хранит адаптер)."""
        params: dict[str, Any] = {"timeout": int(timeout), "limit": int(limit)}
        if self.marker is not None:
            params["marker"] = int(self.marker)
        if types:
            params["types"] = ",".join(str(item) for item in types)

        try:
            status, body = await self._call("GET", "updates", params=params)
        except httpx.HTTPError as exc:
            log.warning("MAX getUpdates: %s", exc)
            return []

        if status != 200:
            log.warning("MAX getUpdates: %s", body.get("message") or status)
            return []

        marker = body.get("marker")
        if isinstance(marker, int):
            self.marker = marker

        updates = body.get("updates")
        return [item for item in (updates or []) if isinstance(item, dict)]

    def normalize(self, update: dict[str, Any]) -> Optional[InboundEvent]:
        """Привести событие платформы к событию гейтвея."""
        if not isinstance(update, dict):
            return None
        update_type = str(update.get("update_type") or "")
        if update_type == "message_created":
            message = update.get("message")
            if not isinstance(message, dict):
                return None
            return self._normalize_message(update, message)
        if update_type == "message_callback":
            return self._normalize_callback(update)
        if update_type == "bot_started":
            return self._normalize_bot_started(update)
        if update_type in ("bot_added", "bot_removed"):
            chat_id = update.get("chat_id")
            chat = update.get("chat")
            if chat_id is None and isinstance(chat, dict):
                chat_id = chat.get("chat_id")
            log.info("MAX: %s chat_id=%s", update_type, chat_id)
            return None
        if update_type == "message_edited":
            return None
        return None

    def observe_update(self, update: dict[str, Any]) -> Optional[SystemEvent]:
        """Системное событие чата из сырого обновления (``normalize`` не меняется).

        ``bot_added``/``bot_removed`` → :class:`SystemEvent` с ``event``,
        ``platform="max"``, ``chat_type``, ``chat_id``, ``title``,
        ``member_count`` и ``at``. Прочие обновления — ``None``.
        """
        if not isinstance(update, dict):
            return None
        update_type = str(update.get("update_type") or "")
        if update_type not in ("bot_added", "bot_removed"):
            return None
        chat = update.get("chat")
        chat = chat if isinstance(chat, dict) else {}
        chat_id = update.get("chat_id")
        if chat_id is None:
            chat_id = chat.get("chat_id", chat.get("id"))
        if chat_id is None:
            return None
        raw_kind = chat.get("type") or update.get("chat_type")
        is_channel = bool(
            chat.get("is_channel")
            or update.get("is_channel")
            or str(raw_kind or "").lower() == "channel"
        )
        chat_type = resolve_chat_type(raw_kind, is_channel=is_channel)
        title = chat.get("title") or update.get("title")
        member_count = (
            chat.get("participants_count")
            if chat.get("participants_count") is not None
            else chat.get("member_count")
        )
        if member_count is None:
            member_count = update.get("participants_count")
        try:
            member_count_value = int(member_count) if member_count is not None else None
        except (TypeError, ValueError):
            member_count_value = None
        user = update.get("user") if isinstance(update.get("user"), dict) else {}
        if not user and isinstance(update.get("sender"), dict):
            user = update["sender"]
        user_id = user.get("user_id") if user else update.get("user_id")
        return SystemEvent(
            event=update_type,
            platform=self.platform,
            chat_type=chat_type,
            chat_id=str(chat_id),
            title=str(title) if title else None,
            username=_username(user),
            member_count=member_count_value,
            at=_timestamp_iso(update.get("timestamp")),
            user_id=str(user_id) if user_id is not None else None,
            detail=None,
        )

    def _normalize_bot_started(self, update: dict[str, Any]) -> Optional[InboundEvent]:
        """``bot_started`` → синтетическое событие ``/start`` в личном диалоге."""
        user = update.get("user") if isinstance(update.get("user"), dict) else {}
        if not user:
            sender = update.get("sender") if isinstance(update.get("sender"), dict) else {}
            user = sender
        if not user and update.get("user_id") is not None:
            user = {"user_id": update.get("user_id")}
        chat_id = update.get("chat_id") or user.get("user_id")
        if chat_id is None:
            return None
        timestamp = update.get("timestamp")
        event_id = (
            f"bot_started:{chat_id}:{timestamp}" if timestamp is not None else None
        )
        return InboundEvent(
            text="/start",
            author=Author(
                user_id=str(user.get("user_id") or chat_id),
                name=_display_name(user) or None,
                username=_username(user),
            ),
            source=Source(
                platform=self.platform,
                chat_type="dm",
                chat_id=str(chat_id),
                thread_id=None,
            ),
            message_type=MessageType.TEXT,
            attachments=[],
            reply_to=None,
            event_id=event_id,
            mentions_bot=False,
            reply_to_bot=False,
            message_id=None,
        )

    def _normalize_message(
        self, update: dict[str, Any], message: dict[str, Any]
    ) -> Optional[InboundEvent]:
        recipient = message.get("recipient")
        recipient = recipient if isinstance(recipient, dict) else {}

        chat_id = recipient.get("chat_id") or update.get("chat_id")
        if chat_id is None:
            return None
        chat_type = resolve_chat_type(
            recipient.get("chat_type"),
            is_channel=bool(update.get("is_channel")),
        )

        sender = message.get("sender")
        if not isinstance(sender, dict):
            sender = update.get("user") if isinstance(update.get("user"), dict) else {}

        # Self-loop: собственное сообщение бота не адресуем и не дедуплицируем.
        bot_id = self.bot.get("user_id") if isinstance(self.bot, dict) else None
        sender_id = sender.get("user_id")
        if bot_id is not None and sender_id is not None and str(sender_id) == str(bot_id):
            return None

        author = Author(
            user_id=str(sender.get("user_id") or recipient.get("user_id") or chat_id),
            name=_display_name(sender) or None,
            username=_username(sender),
        )
        source = Source(
            platform=self.platform,
            chat_type=chat_type,
            chat_id=str(chat_id),
            thread_id=None,
        )

        body = message.get("body")
        body = body if isinstance(body, dict) else {}
        message_type, attachments = self._content(body.get("attachments"))
        text = str(body.get("text") or "")
        link = message.get("link")
        mid = message_mid(message)

        return InboundEvent(
            text=text,
            author=author,
            source=source,
            message_type=message_type,
            attachments=attachments,
            reply_to=self._reply_to(link),
            event_id=mid,
            mentions_bot=self._mentions_bot(text),
            reply_to_bot=self._reply_to_bot(link),
            message_id=mid,
        )

    def _normalize_callback(self, update: dict[str, Any]) -> Optional[InboundEvent]:
        callback = update.get("callback")
        if not isinstance(callback, dict):
            return None

        message = update.get("message") if isinstance(update.get("message"), dict) else {}
        recipient = message.get("recipient") if isinstance(message.get("recipient"), dict) else {}
        chat_id = update.get("chat_id") or recipient.get("chat_id")
        if chat_id is None:
            return None

        user = callback.get("user") if isinstance(callback.get("user"), dict) else {}
        text = str(callback.get("payload") or "")
        callback_id = callback.get("callback_id")
        return InboundEvent(
            text=text,
            author=Author(
                user_id=str(user.get("user_id") or chat_id),
                name=_display_name(user) or None,
                username=_username(user),
            ),
            source=Source(
                platform=self.platform,
                chat_type=resolve_chat_type(
                    recipient.get("chat_type"),
                    is_channel=bool(update.get("is_channel")),
                ),
                chat_id=str(chat_id),
                thread_id=None,
            ),
            message_type=MessageType.TEXT,
            event_id=str(callback_id) if callback_id is not None else None,
            mentions_bot=self._mentions_bot(text),
            reply_to_bot=True,
            message_id=message_mid(message),
            is_callback=True,
        )

    def _mentions_bot(self, text: str) -> bool:
        """Упомянут ли бот: ``@<username>`` или команда ``/cmd@username``."""
        username = str(self.bot.get("username") or "").strip()
        if not username:
            return False
        return has_mention(text, username) or command_mentions_bot(text, username)

    def _reply_to_bot(self, link: Any) -> bool:
        """Является ли сообщение ответом на сообщение этого бота."""
        if not isinstance(link, dict):
            return False
        if str(link.get("type") or "") != "reply":
            return False
        message = link.get("message")
        if not isinstance(message, dict):
            return False
        sender = message.get("sender")
        bot_id = self.bot.get("user_id")
        if not isinstance(sender, dict) or bot_id is None:
            return False
        return str(sender.get("user_id")) == str(bot_id)

    @staticmethod
    def _content(attachments: Any) -> tuple[MessageType, list[str]]:
        if not isinstance(attachments, list):
            return MessageType.TEXT, []

        message_type = MessageType.TEXT
        found: list[str] = []
        for item in attachments:
            if not isinstance(item, dict):
                continue
            mapped = ATTACHMENT_TYPES.get(str(item.get("type") or ""))
            if mapped is None:
                continue
            if message_type is MessageType.TEXT:
                message_type = mapped
            payload = item.get("payload")
            if isinstance(payload, dict):
                # URL — временная прямая ссылка из Update, токен — fallback.
                value = payload.get("url") or payload.get("token")
                if value:
                    found.append(str(value))
        return message_type, found

    @staticmethod
    def _reply_to(link: Any) -> Optional[str]:
        if not isinstance(link, dict):
            return None
        if str(link.get("type") or "") != "reply":
            return None
        message = link.get("message")
        if isinstance(message, dict) and message.get("mid") is not None:
            return str(message["mid"])
        return None

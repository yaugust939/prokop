"""Адаптер платформы Telegram поверх HTTP Bot API.

Реализация контракта :class:`~prokop.gateway.adapters.PlatformAdapter` без
новых зависимостей: HTTP через уже используемый `httpx`. Клиент можно
инжектировать — тесты подменяют транспорт и не выходят в сеть.

Входящие сообщения приводятся к нормализованному событию гейтвея
(:meth:`TelegramAdapter.normalize`), обновления забираются длинным опросом
(:meth:`TelegramAdapter.get_updates`). Цикл опроса намеренно не входит в
адаптер: политику запуска определяет вызывающий код.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional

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
from prokop.gateway.addressing import (
    command_mentions_bot,
    has_mention,
)
from prokop.gateway.events import Author, InboundEvent, MessageType, Source, SystemEvent
from prokop.logging_setup import get_logger

log = get_logger("gateway.telegram")

#: Базовый адрес Bot API.
DEFAULT_BASE_URL = "https://api.telegram.org"

#: Таймаут HTTP-клиента по умолчанию, секунд (больше длинного опроса).
DEFAULT_TIMEOUT = 60.0

#: Предел размера скачиваемого вложения — 20 MiB.
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

#: Виды чатов платформы → вид чата события.
CHAT_KINDS: dict[str, str] = {
    "private": "dm",
    "group": "group",
    "supergroup": "group",
    "channel": "channel",
}

#: Ключи сообщения → тип вложения (порядок проверки важен).
MEDIA_KEYS: tuple[tuple[str, MessageType], ...] = (
    ("photo", MessageType.PHOTO),
    ("video", MessageType.VIDEO),
    ("audio", MessageType.AUDIO),
    ("voice", MessageType.AUDIO),
    ("document", MessageType.DOCUMENT),
    ("sticker", MessageType.STICKER),
)


def error_category(status: int) -> ErrorCategory:
    """Категория ошибки контракта по коду ответа платформы."""
    if status in (401, 403):
        return ErrorCategory.AUTH
    if status == 429:
        return ErrorCategory.RATE_LIMIT
    if status >= 500:
        return ErrorCategory.TRANSIENT
    if 400 <= status < 500:
        return ErrorCategory.INVALID
    return ErrorCategory.UNKNOWN


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _detail(response: httpx.Response) -> str:
    body = _safe_json(response)
    description = body.get("description")
    return str(description) if description else f"HTTP {response.status_code}"


def _display_name(sender: dict[str, Any]) -> str:
    parts = [sender.get("first_name"), sender.get("last_name")]
    name = " ".join(str(part) for part in parts if part)
    return name or str(sender.get("username") or "")


def _username(sender: Any) -> Optional[str]:
    """Никнейм пользователя Telegram (``None``, если не задан)."""
    if not isinstance(sender, dict):
        return None
    value = str(sender.get("username") or "").strip()
    return value or None


class TelegramAdapter(PlatformAdapter):
    """Адаптер Telegram (Bot API, длинный опрос)."""

    platform = "telegram"
    max_text_length = 4096

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        if not token:
            raise ValueError("не задан токен бота Telegram")
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client = client
        self._owns_client = client is None
        #: Сведения о боте после подключения.
        self.bot: dict[str, Any] = {}
        #: Указатель продолжения длинного опроса (курсор контракта опроса).
        self.offset: Optional[int] = None

    @property
    def cursor(self) -> Optional[int]:
        """Курсор опроса: следующее ожидаемое смещение обновлений."""
        return self.offset

    # ── HTTP ──────────────────────────────────────────────────────

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    def _url(self, method: str) -> str:
        return f"{self.base_url}/bot{self.token}/{method}"

    async def _call(
        self, method: str, payload: Optional[dict[str, Any]] = None
    ) -> tuple[int, dict[str, Any]]:
        """Вызвать метод Bot API. Сетевые ошибки пробрасываются наружу."""
        response = await self._http().post(self._url(method), json=payload or {})
        return response.status_code, _safe_json(response)

    async def _post(self, method: str, payload: dict[str, Any]) -> SendResult:
        """Вызвать метод и вернуть результат контракта (без исключений)."""
        try:
            response = await self._http().post(self._url(method), json=payload)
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
        if body.get("ok") is False:
            code = body.get("error_code")
            category = error_category(int(code)) if isinstance(code, int) else ErrorCategory.UNKNOWN
            return SendResult.failure(category, detail=str(body.get("description") or ""))
        result = body.get("result")
        message_id = None
        if isinstance(result, dict) and result.get("message_id") is not None:
            message_id = str(result["message_id"])
        return SendResult.success(message_id)

    # ── контракт ──────────────────────────────────────────────────

    async def connect(self) -> None:
        """Проверить учётные данные (``getMe``)."""
        try:
            status, body = await self._call("getMe")
        except httpx.HTTPError as exc:
            raise SendError(f"Telegram: подключение не удалось (сеть): {exc}") from exc

        if status != 200 or not body.get("ok"):
            category = error_category(status).value
            detail = body.get("description") or f"HTTP {status}"
            raise SendError(f"Telegram: подключение не удалось ({category}): {detail}")

        result = body.get("result")
        self.bot = result if isinstance(result, dict) else {}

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
        thread_id: Optional[str] = None,
    ) -> SendResult:
        """Отправить текст, разбив его по лимиту платформы.

        ``thread_id`` — тема (тред) чата: каждая часть уходит в ту же тему,
        иначе ответ из темы уехал бы в общий чат.
        """
        parts = split_text(text, self.max_text_length)
        if not parts:
            return SendResult.failure(ErrorCategory.INVALID, detail="пустой текст")

        last_id: Optional[str] = None
        for index, part in enumerate(parts):
            payload: dict[str, Any] = {"chat_id": chat_id, "text": part}
            if reply_to and index == 0:
                payload["reply_to_message_id"] = _as_int(reply_to)
            if thread_id is not None:
                payload["message_thread_id"] = _as_int(thread_id)
            result = await self._post("sendMessage", payload)
            if not result.ok:
                return result
            last_id = result.message_id or last_id
        return SendResult.success(last_id)

    def set_cursor(self, cursor: Any) -> bool:
        """Восстановить сохранённое смещение опроса; ``False`` — не число."""
        try:
            self.offset = int(cursor)
        except (TypeError, ValueError):
            return False
        return True

    async def set_typing(self, chat_id: str, *, action: str = "typing") -> None:
        """Показать индикатор набора (сбой не поднимается наружу)."""
        await self._post("sendChatAction", {"chat_id": chat_id, "action": action})

    async def chat_info(self, chat_id: str) -> ChatInfo:
        """Информация о чате; при сбое — минимальные сведения."""
        try:
            status, body = await self._call("getChat", {"chat_id": chat_id})
        except httpx.HTTPError as exc:
            log.warning("getChat: %s", exc)
            return ChatInfo(chat_id=str(chat_id))

        if status != 200 or not body.get("ok"):
            log.warning("getChat: %s", body.get("description") or status)
            return ChatInfo(chat_id=str(chat_id))

        data = body.get("result")
        if not isinstance(data, dict):
            return ChatInfo(chat_id=str(chat_id))
        return ChatInfo(
            chat_id=str(data.get("id", chat_id)),
            title=data.get("title") or data.get("username") or data.get("first_name"),
            kind=CHAT_KINDS.get(str(data.get("type") or ""), "dm"),
        )

    async def send_media(
        self,
        chat_id: str,
        path: str,
        *,
        caption: Optional[str] = None,
    ) -> SendResult:
        """Отправить файл как документ."""
        file_path = Path(path)
        if not file_path.is_file():
            return SendResult.failure(
                ErrorCategory.INVALID, detail=f"файл не найден: {path}"
            )

        data: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption
        try:
            with open(file_path, "rb") as handle:
                response = await self._http().post(
                    self._url("sendDocument"),
                    data=data,
                    files={"document": (file_path.name, handle)},
                )
        except httpx.HTTPError as exc:
            return SendResult.failure(ErrorCategory.NETWORK, detail=str(exc))
        except OSError as exc:
            return SendResult.failure(ErrorCategory.INVALID, detail=str(exc))
        return self._to_result(response)

    # ── вложения ──────────────────────────────────────────────────

    def _redact(self, text: str) -> str:
        """Убрать токен из текста перед записью в лог или ошибку."""
        if self.token and self.token in text:
            return text.replace(self.token, "***")
        return text

    async def fetch_attachment(
        self, attachment: str
    ) -> Optional[FetchedAttachment]:
        """Скачать вложение Telegram по ``file_id``.

        Два шага Bot API: ``getFile`` даёт ``file_path``, затем файл
        скачивается потоково с ``/file/bot<token>/<file_path>``. Любой сбой
        (сеть, HTTP-ошибка, отсутствие ``file_path``, превышение
        :data:`MAX_ATTACHMENT_BYTES`) даёт ``None`` и предупреждение без
        токена: токен живёт только в URL запроса и в лог не попадает.
        """
        file_id = str(attachment or "").strip()
        if not file_id:
            log.warning("getFile: пустой идентификатор вложения")
            return None

        try:
            status, body = await self._call("getFile", {"file_id": file_id})
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            log.warning("getFile: сбой сети (%s)", type(exc).__name__)
            return None
        except Exception as exc:  # noqa: BLE001 — вложение не должно ронять ход
            log.warning("getFile: сбой (%s)", type(exc).__name__)
            return None

        if status != 200 or not body.get("ok"):
            description = str(body.get("description") or f"HTTP {status}")
            log.warning("getFile: %s", self._redact(description))
            return None

        result = body.get("result")
        file_path = result.get("file_path") if isinstance(result, dict) else None
        if not isinstance(file_path, str) or not file_path.strip():
            log.warning("getFile: ответ без file_path")
            return None
        file_path = file_path.strip()
        filename = PurePosixPath(file_path).name or "attachment"
        url = f"{self.base_url}/file/bot{self.token}/{file_path.lstrip('/')}"

        try:
            async with self._http().stream("GET", url) as response:
                if response.status_code != 200:
                    log.warning(
                        "скачивание вложения: HTTP %s", response.status_code
                    )
                    return None
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > MAX_ATTACHMENT_BYTES:
                    log.warning(
                        "скачивание вложения: размер больше %s байт",
                        MAX_ATTACHMENT_BYTES,
                    )
                    return None
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > MAX_ATTACHMENT_BYTES:
                        log.warning(
                            "скачивание вложения: размер больше %s байт",
                            MAX_ATTACHMENT_BYTES,
                        )
                        return None
                content_type = response.headers.get("content-type")
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            log.warning("скачивание вложения: сбой сети (%s)", type(exc).__name__)
            return None
        except Exception as exc:  # noqa: BLE001 — вложение не должно ронять ход
            log.warning("скачивание вложения: сбой (%s)", type(exc).__name__)
            return None

        return FetchedAttachment(
            data=bytes(chunks),
            filename=filename,
            content_type=content_type,
        )

    # ── входящие ──────────────────────────────────────────────────

    async def get_updates(
        self,
        offset: Optional[int] = None,
        *,
        timeout: int = 25,
    ) -> list[dict[str, Any]]:
        """Забрать обновления длинным опросом.

        Позиция продолжения хранится в адаптере: явный аргумент ``offset``
        перекрывает сохранённый курсор, а полученные обновления сдвигают
        курсор на ``update_id + 1``.
        """
        if offset is not None:
            self.offset = int(offset)
        payload: dict[str, Any] = {"timeout": int(timeout)}
        if self.offset is not None:
            payload["offset"] = int(self.offset)
        try:
            status, body = await self._call("getUpdates", payload)
        except httpx.HTTPError as exc:
            log.warning("getUpdates: %s", exc)
            return []

        if status != 200 or not body.get("ok"):
            log.warning("getUpdates: %s", body.get("description") or status)
            return []

        updates = body.get("result")
        result = [item for item in (updates or []) if isinstance(item, dict)]
        self._advance(result)
        return result

    def _advance(self, updates: list[dict[str, Any]]) -> None:
        """Сдвинуть курсор на следующее ожидаемое обновление."""
        last = self.offset
        for update in updates:
            value = update.get("update_id")
            if not isinstance(value, int):
                continue
            candidate = value + 1
            if last is None or candidate > last:
                last = candidate
        self.offset = last

    def normalize(self, update: dict[str, Any]) -> Optional[InboundEvent]:
        """Привести сырое обновление к событию гейтвея."""
        if not isinstance(update, dict):
            return None
        message = (
            update.get("message")
            or update.get("edited_message")
            or update.get("channel_post")
        )
        if not isinstance(message, dict):
            return None

        chat = message.get("chat")
        if not isinstance(chat, dict) or chat.get("id") is None:
            return None

        sender = message.get("from")
        sender = sender if isinstance(sender, dict) else {}
        author = Author(
            user_id=str(sender.get("id") or chat.get("id")),
            name=_display_name(sender) or None,
            username=_username(sender),
        )

        thread_id = message.get("message_thread_id")
        source = Source(
            platform=self.platform,
            chat_type=CHAT_KINDS.get(str(chat.get("type") or ""), "dm"),
            chat_id=str(chat.get("id")),
            thread_id=str(thread_id) if thread_id is not None else None,
        )

        message_type, attachments = self._content(message)
        reply = message.get("reply_to_message")
        reply_to = (
            str(reply.get("message_id"))
            if isinstance(reply, dict) and reply.get("message_id") is not None
            else None
        )
        text = str(message.get("text") or message.get("caption") or "")
        update_id = update.get("update_id")

        return InboundEvent(
            text=text,
            author=author,
            source=source,
            message_type=message_type,
            attachments=attachments,
            reply_to=reply_to,
            event_id=str(update_id) if update_id is not None else None,
            mentions_bot=self._mentions_bot(message, text),
            reply_to_bot=self._reply_to_bot(reply),
        )

    def observe_update(self, update: dict[str, Any]) -> Optional[SystemEvent]:
        """Системное событие чата по ``my_chat_member``/``chat_member``.

        Переход статуса участника-бота: ``member``/``administrator`` →
        ``bot_added``, ``left``/``kicked`` → ``bot_removed``. ``normalize``
        не меняется (служебные обновления по-прежнему дают ``None``).
        """
        if not isinstance(update, dict):
            return None
        payload = None
        for key in ("my_chat_member", "chat_member"):
            candidate = update.get(key)
            if isinstance(candidate, dict):
                payload = candidate
                break
        if payload is None:
            return None
        chat = payload.get("chat")
        if not isinstance(chat, dict) or chat.get("id") is None:
            return None
        old = payload.get("old_chat_member")
        new = payload.get("new_chat_member")
        old = old if isinstance(old, dict) else {}
        new = new if isinstance(new, dict) else {}
        old_status = str(old.get("status") or "").lower()
        new_status = str(new.get("status") or "").lower()
        added = {"member", "administrator", "creator"}
        removed = {"left", "kicked"}
        name: Optional[str] = None
        if new_status in added and old_status not in added:
            name = "bot_added"
        elif new_status in removed and old_status not in removed:
            name = "bot_removed"
        elif new_status in added and not old_status and update.get("my_chat_member"):
            name = "bot_added"
        elif new_status in removed and not old_status and update.get("my_chat_member"):
            name = "bot_removed"
        if name is None:
            return None
        user = new.get("user") if isinstance(new.get("user"), dict) else {}
        if not user and isinstance(payload.get("from"), dict):
            user = payload["from"]
        user_id = user.get("id") if user else None
        timestamp = payload.get("date")
        if timestamp is None:
            timestamp = update.get("date")
        at = None
        if isinstance(timestamp, (int, float)):
            try:
                at = datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                at = None
        member_count = chat.get("member_count")
        try:
            member_count_value = int(member_count) if member_count is not None else None
        except (TypeError, ValueError):
            member_count_value = None
        return SystemEvent(
            event=name,
            platform=self.platform,
            chat_type=CHAT_KINDS.get(str(chat.get("type") or ""), "dm"),
            chat_id=str(chat.get("id")),
            title=str(chat.get("title")) if chat.get("title") else None,
            username=str(chat.get("username")) if chat.get("username") else None,
            member_count=member_count_value,
            at=at,
            user_id=str(user_id) if user_id is not None else None,
            detail=new_status or None,
        )

    def _mentions_bot(self, message: dict[str, Any], text: str) -> bool:
        """Упомянут ли бот: entity упоминания или команда ``/cmd@bot``."""
        username = str(self.bot.get("username") or "").strip()
        bot_id = self.bot.get("id")

        for entities_key, source_key in (
            ("entities", "text"),
            ("caption_entities", "caption"),
        ):
            entities = message.get(entities_key)
            if not isinstance(entities, list):
                continue
            source = str(message.get(source_key) or "")
            for entity in entities:
                if not isinstance(entity, dict):
                    continue
                kind = str(entity.get("type") or "")
                if kind == "text_mention":
                    user = entity.get("user")
                    if (
                        isinstance(user, dict)
                        and bot_id is not None
                        and str(user.get("id")) == str(bot_id)
                    ):
                        return True
                elif kind == "mention":
                    mention = _entity_text(source, entity)
                    if mention and _is_bot_username(mention, username):
                        return True
                    if has_mention(source, username):
                        return True

        return command_mentions_bot(text, username)

    def _reply_to_bot(self, reply: Any) -> bool:
        """Является ли сообщение ответом на сообщение этого бота."""
        if not isinstance(reply, dict):
            return False
        sender = reply.get("from")
        bot_id = self.bot.get("id")
        if not isinstance(sender, dict) or bot_id is None:
            return False
        return str(sender.get("id")) == str(bot_id)

    @staticmethod
    def _content(message: dict[str, Any]) -> tuple[MessageType, list[str]]:
        for key, kind in MEDIA_KEYS:
            value = message.get(key)
            if not value:
                continue
            file_id: Optional[str] = None
            if isinstance(value, list) and value:
                last = value[-1]
                if isinstance(last, dict):
                    file_id = last.get("file_id")
            elif isinstance(value, dict):
                file_id = value.get("file_id")
            return kind, ([str(file_id)] if file_id else [])
        if message.get("text"):
            return MessageType.TEXT, []
        return MessageType.UNKNOWN, []


def _as_int(value: Any) -> Any:
    """Привести идентификатор к числу, если это возможно (платформа ждёт число)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _entity_text(text: str, entity: dict[str, Any]) -> str:
    """Вырезать фрагмент текста, на который указывает entity."""
    offset = entity.get("offset")
    length = entity.get("length")
    if not isinstance(offset, int) or not isinstance(length, int):
        return ""
    if offset < 0 or length <= 0 or offset + length > len(text):
        return ""
    return text[offset : offset + length]


def _is_bot_username(mention: str, username: str) -> bool:
    """Упоминание ``@name`` относится именно к боту ``username``.

    Сравнение идёт по полному имени: ``@bot_extra`` — не ``@bot``.
    """
    name = (username or "").strip().lstrip("@").lower()
    if not name:
        return False
    return mention.strip().lstrip("@").lower() == name


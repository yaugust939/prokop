"""Адаптер платформы VK поверх Bots Long Poll API.

Документация платформы:

- длинный опрос — https://dev.vk.com/ru/api/bots-long-poll/getting-started
  (``groups.getLongPollServer`` выдаёт ``server``/``key``/``ts``, дальше
  события забираются с ``act=a_check``, ``key``, ``ts`` и ``wait``);
- отправка — https://dev.vk.com/ru/method/messages.send
  (``peer_id`` + ``message`` + ``random_id``; лимит текста одного
  сообщения — 4096 символов, отсюда :data:`MAX_TEXT_LENGTH`);
- индикатор набора — https://dev.vk.com/ru/method/messages.setActivity
  (принимает ``user_id``, поэтому для бесед неприменим);
- информация о чате — https://dev.vk.com/ru/method/messages.getConversationsById.

Отличия от Telegram и MAX, учтённые здесь:

- ошибки приходят не кодом HTTP, а конвертом ``{"error": {"error_code",
  "error_msg"}}`` при ответе 200 — поэтому категория считается и по статусу,
  и по коду платформы;
- курсор опроса составной: ``ts`` (позиция), ``server`` (адрес опроса) и
  ``key`` (ключ сессии опроса). ``ts`` — собственно курсор, ``server`` и
  ``key`` перезапрашиваются при ``failed`` 2 и 3;
- ``random_id`` защищает от дублей: платформа склеивает повторы с одинаковым
  идентификатором, поэтому у каждой части и у каждого вызова отправки он свой
  (иначе второе сообщение с тем же текстом платформа проглотила бы);
- упоминание бота в беседе — разметка ``[club<group_id>|Имя]`` либо
  ``@<screen_name>`` сообщества;
- токен уходит заголовком ``Authorization``, а не параметром запроса: так он
  не попадает ни в URL, ни в тексты сетевых ошибок и логи.

Медиа, интерактивные карточки и редактирование в этой волне не поддерживаются:
наследуются заглушки :class:`~prokop.gateway.adapters.PlatformAdapter`,
возвращающие ``UNSUPPORTED``.

Клиент ``httpx`` инжектируется — тесты подменяют транспорт и не выходят в сеть.
"""

from __future__ import annotations

import hashlib
import random
from typing import Any, Optional

import httpx

from prokop.gateway.adapters import (
    ChatInfo,
    ErrorCategory,
    PlatformAdapter,
    SendError,
    SendResult,
    split_text,
)
from prokop.gateway.addressing import has_mention
from prokop.gateway.events import Author, InboundEvent, MessageType, Source, SystemEvent
from prokop.logging_setup import get_logger

log = get_logger("gateway.vk")

#: Базовый адрес методов API (версия — параметром ``v``).
DEFAULT_BASE_URL = "https://api.vk.com/method"

#: Версия API по умолчанию.
DEFAULT_API_VERSION = "5.199"

#: Таймаут HTTP-клиента по умолчанию, секунд (больше длинного опроса).
DEFAULT_TIMEOUT = 60.0

#: Предел длины текста одного сообщения (документация ``messages.send``).
MAX_TEXT_LENGTH = 4096

#: Порог адреса получателя, с которого ``peer_id`` означает беседу.
CONVERSATION_PEER_THRESHOLD = 2_000_000_000

#: Вид чата платформы (выводится из ``peer_id``).
CHAT_KINDS: dict[str, str] = {
    "dm": "dm",
    "group": "group",
    "channel": "channel",
}

#: Ключи конверта ошибки.
ERROR_KEY = "error"

#: Разметка упоминания сообщества в тексте сообщения.
MENTION_PREFIXES: tuple[str, ...] = ("club", "public")

#: Тип вложения платформы → тип сообщения события.
ATTACHMENT_TYPES: dict[str, MessageType] = {
    "photo": MessageType.PHOTO,
    "video": MessageType.VIDEO,
    "audio": MessageType.AUDIO,
    "doc": MessageType.DOCUMENT,
    "sticker": MessageType.STICKER,
}

#: Коды платформы, означающие отказ авторизации.
AUTH_CODES = frozenset({5, 15})

#: Коды платформы, означающие превышение частоты (в том числе «flood control»).
RATE_LIMIT_CODES = frozenset({6, 9})

#: Коды платформы, означающие временный сбой на стороне сервиса.
TRANSIENT_CODES = frozenset({1, 2, 10})

#: Коды платформы, означающие неверный запрос.
INVALID_CODES = frozenset({14, 100, 113, 901})


def generate_random_id() -> int:
    """Уникальный идентификатор отправки (неотрицательный int32)."""
    return random.randint(0, 2**31 - 1)


def random_id_for(event_id: Optional[str], index: int = 0) -> int:
    """``random_id``: производный от события и номера части либо уникальный.

    Платформа склеивает сообщения с одинаковым ``random_id``. Поэтому:
    известен ``event_id`` — значение детерминировано (повтор ответа на то же
    событие идемпотентен), неизвестен — новый идентификатор на каждый вызов
    (две разные отправки не склеиваются).
    """
    if not event_id:
        return generate_random_id()
    digest = hashlib.blake2s(
        f"{event_id}:{int(index)}".encode("utf-8"), digest_size=4
    ).digest()
    return int.from_bytes(digest, "big") & 0x7FFFFFFF


def error_category(status: int) -> ErrorCategory:
    """Категория ошибки контракта по коду ответа HTTP."""
    if status in (401, 403):
        return ErrorCategory.AUTH
    if status == 429:
        return ErrorCategory.RATE_LIMIT
    if status >= 500:
        return ErrorCategory.TRANSIENT
    if 400 <= status < 500:
        return ErrorCategory.INVALID
    return ErrorCategory.UNKNOWN


def code_category(code: int) -> ErrorCategory:
    """Категория ошибки контракта по коду ошибки платформы."""
    if code in AUTH_CODES:
        return ErrorCategory.AUTH
    if code in RATE_LIMIT_CODES:
        return ErrorCategory.RATE_LIMIT
    if code in TRANSIENT_CODES:
        return ErrorCategory.TRANSIENT
    if code in INVALID_CODES:
        return ErrorCategory.INVALID
    return ErrorCategory.UNKNOWN


def chat_kind(peer_id: Any) -> str:
    """Вид чата по адресу получателя.

    ``peer_id`` беседы выдаётся платформой со смещением
    :data:`CONVERSATION_PEER_THRESHOLD`; положительные меньшие значения —
    личный диалог; отрицательные встречаются у сообществ.
    """
    value = _as_int(peer_id)
    if not isinstance(value, int):
        return "dm"
    if value >= CONVERSATION_PEER_THRESHOLD:
        return "group"
    if value > 0:
        return "dm"
    return "channel"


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


def _error_message(body: dict[str, Any]) -> str:
    """Текст ошибки платформы из конверта (без значений токена)."""
    error = body.get(ERROR_KEY)
    if isinstance(error, dict):
        message = error.get("error_msg")
        if message:
            return str(message)
        code = error.get("error_code")
        if code is not None:
            return f"код платформы {code}"
    return ""


def _error_code(body: dict[str, Any]) -> Optional[int]:
    error = body.get(ERROR_KEY)
    if not isinstance(error, dict):
        return None
    code = error.get("error_code")
    return code if isinstance(code, int) else None


def _attachment_token(item: dict[str, Any], kind: str) -> str:
    """Обезличенный идентификатор вложения (``owner_id + "_" + id``)."""
    payload = item.get(kind)
    if not isinstance(payload, dict):
        return ""
    owner = payload.get("owner_id")
    ident = payload.get("id")
    if owner is None or ident is None:
        return ""
    return f"{owner}_{ident}"


class VkAdapter(PlatformAdapter):
    """Адаптер VK (Bots Long Poll API)."""

    platform = "vk"
    max_text_length = MAX_TEXT_LENGTH
    #: Повтор отправки безопасен: ``random_id`` производен от ``event_id``,
    #: поэтому платформа считает повтор тем же сообщением.
    retry_safe = True

    def __init__(
        self,
        token: str,
        group_id: Any,
        *,
        base_url: str = DEFAULT_BASE_URL,
        api_version: str = DEFAULT_API_VERSION,
        timeout: float = DEFAULT_TIMEOUT,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        if not token:
            raise ValueError("не задан токен сообщества VK")
        self.token = token
        self.group_id = _as_int(group_id)
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.timeout = timeout
        self._client = client
        self._owns_client = client is None
        #: Сведения о сообществе после подключения (``groups.getById``).
        self.group: dict[str, Any] = {}
        #: Курсор опроса: позиция ``ts``, адрес ``server`` и ключ ``key``.
        self.cursor: dict[str, Any] = {"ts": None, "server": None, "key": None}

    # ── HTTP ──────────────────────────────────────────────────────

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    def _url(self, method: str) -> str:
        return f"{self.base_url}/{method}"

    @property
    def _headers(self) -> dict[str, str]:
        """Токен — заголовком: в URL и тексты ошибок он не попадает."""
        return {"Authorization": f"Bearer {self.token}"}

    async def _call(
        self, method: str, params: Optional[dict[str, Any]] = None
    ) -> tuple[int, dict[str, Any]]:
        """Вызвать метод API. Сетевые ошибки пробрасываются наружу."""
        payload = {key: value for key, value in (params or {}).items() if value is not None}
        payload["v"] = self.api_version
        response = await self._http().request(
            "GET", self._url(method), params=payload, headers=self._headers
        )
        return response.status_code, _safe_json(response)

    async def _send(
        self, method: str, params: Optional[dict[str, Any]] = None
    ) -> SendResult:
        """Вызвать метод и вернуть результат контракта (без исключений)."""
        try:
            status, body = await self._call(method, params)
        except httpx.HTTPError as exc:
            # Текст сетевой ошибки может содержать URL — пишем только класс.
            return SendResult.failure(
                ErrorCategory.NETWORK, detail=type(exc).__name__
            )
        return self._to_result(status, body)

    @staticmethod
    def _to_result(status: int, body: dict[str, Any]) -> SendResult:
        if status != 200:
            return SendResult.failure(
                error_category(status),
                detail=_error_message(body) or f"HTTP {status}",
            )
        code = _error_code(body)
        if code is not None:
            return SendResult.failure(
                code_category(code), detail=_error_message(body) or f"код {code}"
            )
        return SendResult.success(_message_id(body.get("response")))

    # ── контракт ──────────────────────────────────────────────────

    async def connect(self) -> None:
        """Проверить токен и сообщество (``groups.getLongPollServer``)."""
        try:
            status, body = await self._call(
                "groups.getLongPollServer", {"group_id": self.group_id}
            )
        except httpx.HTTPError as exc:
            raise SendError(
                f"VK: подключение не удалось (сеть): {type(exc).__name__}"
            ) from exc

        code = _error_code(body)
        if status != 200 or code is not None:
            category = error_category(status) if status != 200 else code_category(code or 0)
            detail = _error_message(body) or f"HTTP {status}"
            raise SendError(f"VK: подключение не удалось ({category.value}): {detail}")

        response = body.get("response")
        if not isinstance(response, dict) or not self._apply_long_poll(response):
            raise SendError("VK: подключение не удалось (platform): нет данных сервера опроса")

        await self._load_group()

    async def _load_group(self) -> None:
        """Best-effort сведения о сообществе (имя для упоминаний)."""
        try:
            status, body = await self._call(
                "groups.getById", {"group_id": self.group_id, "fields": "screen_name"}
            )
        except httpx.HTTPError as exc:
            log.warning("VK getById: %s", type(exc).__name__)
            return
        if status != 200 or _error_code(body) is not None:
            log.warning("VK getById: %s", _error_message(body) or status)
            return
        response = body.get("response")
        groups = response.get("groups") if isinstance(response, dict) else response
        if isinstance(groups, list) and groups and isinstance(groups[0], dict):
            self.group = groups[0]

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
        event_id: Optional[str] = None,
    ) -> SendResult:
        """Отправить текст, разбив его по лимиту платформы.

        ``random_id`` — параметр идемпотентности платформы: повтор с тем же
        значением она считает тем же сообщением. Поэтому при известном
        ``event_id`` он **производен** от события и номера части (повтор
        ответа после сетевого сбоя не создаёт дубль), а без ``event_id`` —
        уникален на вызов (две разные отправки не склеиваются). Контекст
        ответа передаётся только в первой части.
        """
        parts = split_text(text, self.max_text_length)
        if not parts:
            return SendResult.failure(ErrorCategory.INVALID, detail="пустой текст")

        peer_id = _as_int(chat_id)
        last_id: Optional[str] = None
        for index, part in enumerate(parts):
            params: dict[str, Any] = {
                "peer_id": peer_id,
                "message": part,
                "random_id": random_id_for(event_id, index),
            }
            if reply_to and index == 0:
                params["reply_to"] = _as_int(reply_to)
            result = await self._send("messages.send", params)
            if not result.ok:
                return result
            last_id = result.message_id or last_id
        return SendResult.success(last_id)

    def set_cursor(self, cursor: Any) -> bool:
        """Восстановить сохранённую позицию опроса.

        В состояние пишется только ``ts`` (позиция). Адрес сервера опроса
        всегда берётся из свежего ``connect()`` и не затирается значением из
        файла: старый адрес мог смениться и «повиснуть» мёртвым, а ключ сессии
        опроса в файл не пишется вовсе. Пустое значение не принимается.
        """
        if isinstance(cursor, dict):
            ts = cursor.get("ts")
            if ts is None:
                return False
            self.cursor["ts"] = ts
            return True
        if cursor is None:
            return False
        self.cursor["ts"] = cursor
        return True

    async def set_typing(self, chat_id: str, *, action: str = "typing") -> None:
        """Показать индикатор набора в личном диалоге (сбой не поднимается).

        ``messages.setActivity`` принимает ``user_id``: в беседах платформа
        индикатор не поддерживает, поэтому запрос туда не отправляется.
        """
        peer_id = _as_int(chat_id)
        if chat_kind(peer_id) != "dm":
            log.debug("VK: действие %s неприменимо к беседе", action)
            return
        await self._send(
            "messages.setActivity",
            {
                "user_id": peer_id,
                "type": "typing",
                "group_id": self.group_id,
            },
        )

    async def chat_info(self, chat_id: str) -> ChatInfo:
        """Информация о чате; при сбое — минимальные сведения из адреса."""
        peer_id = _as_int(chat_id)
        kind = chat_kind(peer_id)
        try:
            status, body = await self._call(
                "messages.getConversationsById",
                {"peer_ids": peer_id, "group_id": self.group_id},
            )
        except httpx.HTTPError as exc:
            log.warning("VK getConversationsById: %s", type(exc).__name__)
            return ChatInfo(chat_id=str(chat_id), kind=kind)

        if status != 200 or _error_code(body) is not None:
            log.warning(
                "VK getConversationsById: %s", _error_message(body) or status
            )
            return ChatInfo(chat_id=str(chat_id), kind=kind)

        response = body.get("response")
        items = response.get("items") if isinstance(response, dict) else None
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return ChatInfo(chat_id=str(chat_id), kind=kind)

        item = items[0]
        settings = item.get("chat_settings")
        settings = settings if isinstance(settings, dict) else {}
        peer = item.get("peer")
        peer = peer if isinstance(peer, dict) else {}
        count = settings.get("members_count")
        return ChatInfo(
            chat_id=str(peer.get("id", chat_id)),
            title=settings.get("title"),
            kind=kind,
            member_count=count if isinstance(count, int) else None,
        )

    # ── входящие ──────────────────────────────────────────────────

    def _apply_long_poll(self, response: dict[str, Any]) -> bool:
        """Сохранить адрес сервера, ключ и позицию из ответа платформы."""
        key = response.get("key")
        server = response.get("server")
        ts = response.get("ts")
        if not key or not server or ts is None:
            return False
        self.cursor = {"ts": ts, "server": str(server), "key": str(key)}
        return True

    async def _prepare_long_poll(self) -> bool:
        """Перезапросить адрес сервера и ключ опроса."""
        try:
            status, body = await self._call(
                "groups.getLongPollServer", {"group_id": self.group_id}
            )
        except httpx.HTTPError as exc:
            log.warning("VK getLongPollServer: %s", type(exc).__name__)
            return False
        if status != 200 or _error_code(body) is not None:
            log.warning(
                "VK getLongPollServer: %s", _error_message(body) or status
            )
            return False
        response = body.get("response")
        if not isinstance(response, dict):
            return False
        return self._apply_long_poll(response)

    async def get_updates(self, timeout: int = 25) -> list[dict[str, Any]]:
        """Забрать обновления длинным опросом.

        ``failed: 1`` — история устарела, принимается новый ``ts`` из ответа;
        ``failed: 2`` — ключ устарел, ``failed: 3`` — потеряна история: и то и
        другое требует перезапроса адреса сервера и ключа. Ошибки не
        поднимаются наружу: возвращается пустая пачка, а адрес сервера и ключ
        сбрасываются, чтобы следующий вызов перезапросил их заново (позиция
        ``ts`` при этом сохраняется).
        """
        for _attempt in range(2):
            if not self._cursor_ready() and not await self._prepare_long_poll():
                return []

            params = {
                "act": "a_check",
                "key": self.cursor["key"],
                "ts": self.cursor["ts"],
                "wait": int(timeout),
            }
            try:
                response = await self._http().get(
                    str(self.cursor["server"]), params=params
                )
            except httpx.HTTPError as exc:
                log.warning("VK long poll: %s", type(exc).__name__)
                self._reset_long_poll()
                return []
            if response.status_code != 200:
                log.warning("VK long poll: HTTP %s", response.status_code)
                self._reset_long_poll()
                return []

            body = _safe_json(response)
            failed = body.get("failed")
            if failed == 1:
                new_ts = body.get("ts")
                if new_ts is None:
                    return []
                self.cursor["ts"] = new_ts
                continue
            if failed in (2, 3):
                if not await self._prepare_long_poll():
                    return []
                continue

            new_ts = body.get("ts")
            if new_ts is not None:
                self.cursor["ts"] = new_ts
            updates = body.get("updates")
            return [item for item in (updates or []) if isinstance(item, dict)]
        return []

    def _cursor_ready(self) -> bool:
        return bool(self.cursor.get("server") and self.cursor.get("key")) and (
            self.cursor.get("ts") is not None
        )

    def _reset_long_poll(self) -> None:
        """Сбросить адрес сервера и ключ опроса, сохранив позицию ``ts``.

        Без сброса недоступный сервер (платформа сменила адрес, ключ протух
        при HTTP-ошибке) оставался бы «готовым» навсегда, и следующий
        ``get_updates`` снова бил бы в тот же мёртвый адрес вместо перезапроса
        через ``groups.getLongPollServer``.
        """
        self.cursor["server"] = None
        self.cursor["key"] = None

    def normalize(self, update: dict[str, Any]) -> Optional[InboundEvent]:
        """Привести событие платформы к событию гейтвея."""
        if not isinstance(update, dict):
            return None
        if str(update.get("type") or "") != "message_new":
            return None

        obj = update.get("object")
        if not isinstance(obj, dict):
            return None
        # API >= 5.103 присылает {"message": {...}}, более старые — само сообщение.
        message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        if not isinstance(message, dict):
            return None

        peer_id = message.get("peer_id")
        if peer_id is None:
            return None

        from_id = message.get("from_id")
        # Эхо собственного сообщения сообщества обрабатывать не нужно.
        if message.get("out") and isinstance(from_id, int) and from_id < 0:
            return None

        kind = chat_kind(peer_id)
        text = str(message.get("text") or "")
        message_type, attachments = self._content(message)
        reply_message = message.get("reply_message")
        reply_message = reply_message if isinstance(reply_message, dict) else {}

        return InboundEvent(
            text=text,
            author=Author(
                user_id=str(from_id if from_id is not None else peer_id),
                name=None,
                username=self._sender_username(message),
            ),
            source=Source(
                platform=self.platform,
                chat_type=CHAT_KINDS.get(kind, "dm"),
                chat_id=str(peer_id),
                thread_id=None,
            ),
            message_type=message_type,
            attachments=attachments,
            reply_to=self._reply_to(reply_message),
            event_id=self._event_id(peer_id, message),
            mentions_bot=self._mentions_bot(text),
            reply_to_bot=self._reply_to_bot(reply_message),
        )

    @staticmethod
    def _sender_username(message: dict[str, Any]) -> Optional[str]:
        """Никнейм отправителя, если платформа его прислала (у VK обычно нет)."""
        for key in ("from_user", "sender"):
            user = message.get(key)
            if isinstance(user, dict):
                value = str(user.get("screen_name") or user.get("username") or "").strip()
                if value:
                    return value
        value = str(message.get("from_username") or "").strip()
        return value or None

    def observe_update(self, update: dict[str, Any]) -> Optional[SystemEvent]:
        """VK не присылает системных событий бота в long poll — всегда ``None``."""
        return None

    def _event_id(self, peer_id: Any, message: dict[str, Any]) -> Optional[str]:
        """Идентификатор события: чат + номер сообщения в беседе."""
        number = message.get("conversation_message_id")
        if number is None:
            number = message.get("id")
        if number is None:
            return None
        return f"{peer_id}:{number}"

    def _mentions_bot(self, text: str) -> bool:
        """Упомянут ли бот: разметка сообщества или ``@<screen_name>``."""
        if not text:
            return False
        lowered = text.lower()
        if self.group_id is not None:
            for prefix in MENTION_PREFIXES:
                if f"[{prefix}{self.group_id}|" in lowered:
                    return True
        return has_mention(text, str(self.group.get("screen_name") or ""))

    def _reply_to(self, reply_message: dict[str, Any]) -> Optional[str]:
        ident = reply_message.get("id")
        if ident is None:
            ident = reply_message.get("conversation_message_id")
        return str(ident) if ident is not None else None

    def _reply_to_bot(self, reply_message: dict[str, Any]) -> bool:
        """Ответ на сообщение сообщества: ``from_id`` отрицателен и равен нашему."""
        if not reply_message or self.group_id is None:
            return False
        sender = reply_message.get("from_id")
        if not isinstance(sender, int):
            return False
        return sender == -_as_int(self.group_id)

    @staticmethod
    def _content(message: dict[str, Any]) -> tuple[MessageType, list[str]]:
        attachments = message.get("attachments")
        message_type = MessageType.TEXT
        found: list[str] = []
        if isinstance(attachments, list):
            for item in attachments:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("type") or "")
                mapped = ATTACHMENT_TYPES.get(kind)
                if mapped is None:
                    continue
                if message_type is MessageType.TEXT:
                    message_type = mapped
                token = _attachment_token(item, kind)
                if token:
                    found.append(token)
        if message_type is MessageType.TEXT and not str(message.get("text") or "").strip():
            return MessageType.UNKNOWN, found
        return message_type, found


def _message_id(value: Any) -> Optional[str]:
    """Идентификатор отправленного сообщения из ответа платформы."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dict):
        ident = value.get("message_id")
        if ident is None:
            ident = value.get("id")
        if ident is not None:
            return str(ident)
    return None

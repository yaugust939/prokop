"""Зрение для входящих медиа гейтвея: фото → текст-описание.

Основная модель агента текстовая, поэтому входящее изображение из
мессенджера (MAX и др.) превращается в текстовый блок до модельного хода:

- :class:`OpenAIVisionDescriber` — описание картинки через
  OpenAI-совместимый ``POST {base_url}/chat/completions`` (например,
  локальный ``gigachat-proxy``) с ``image_url`` как data URL ``base64``;
- :class:`MediaIngest` — шов рантайма: скачивает вложение через
  ``adapter.fetch_attachment``, просит описание у ``describer`` и возвращает
  событие с непустым текстом (подпись пользователя сохраняется).

Любой сбой (сеть, HTTP, таймаут, отсутствие настроенного зрения) даёт
заглушку в квадратных скобках, а не пустой prompt: ход не падает. В логи
попадают только тип ошибки и статус — без ключа API, base64 и содержимого
изображения.
"""

from __future__ import annotations

import asyncio
import base64
import re
from dataclasses import replace
from typing import Any, Optional, Protocol, runtime_checkable

import httpx

from prokop.gateway.events import MessageType
from prokop.logging_setup import get_logger

log = get_logger("gateway.vision")

#: Инструкция модулю зрения (русский, кратко + текст дословно).
VISION_PROMPT = (
    "Ты — модуль зрения агента. Опиши изображение по-русски: что изображено, "
    "ключевые детали, весь читаемый текст дословно. Кратко, 2–6 предложений."
)

#: Блок текста события, когда изображение описано.
IMAGE_PREFIX = "[Изображение: "

#: Блок текста события, когда текст распознан OCR (0.21.0).
OCR_TEXT_PREFIX = "[Текст на изображении: "

#: Блок текста события, когда распознан входящий документ (0.23.0).
OCR_FILE_TEXT_PREFIX = "[Текст из файла: "

#: Подсказка в подписи, включающая разметку rich_layout (таблицы/структура).
_OCR_LAYOUT_HINT_RE = re.compile(r"таблиц|разметк|структур|\btable\b", re.IGNORECASE)

#: Расширение по content-type для имени файла части OCR-запроса.
_OCR_CONTENT_EXTENSIONS: dict[str, str] = {
    "image/webp": "webp",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}

#: Content-type файлов, которые принимает DeepSeek OCR API.
_DOCUMENT_OCR_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)

#: Расширения файлов, которые принимает DeepSeek OCR API.
_DOCUMENT_OCR_EXTENSIONS: frozenset[str] = frozenset(
    {
        "jpg",
        "jpeg",
        "png",
        "gif",
        "webp",
        "bmp",
        "tif",
        "tiff",
        "pdf",
        "doc",
        "docx",
        "ppt",
        "pptx",
    }
)

#: Причины заглушек входящего документа.
_DOCUMENT_NO_OCR_REASON = "распознавание документов не настроено"
_DOCUMENT_FAILED_REASON = "текст распознать не удалось"
_DOCUMENT_UNSUPPORTED_REASON = "формат не поддерживается для OCR"

#: Заглушка: не удалось скачать входящий файл.
DOCUMENT_FETCH_FAILED_TEXT = "[Пользователь прислал файл; загрузка не удалась]"

#: Последний резерв рантайма: событие-документ не должно уйти с пустым текстом.
DOCUMENT_FALLBACK_TEXT = "[Пользователь прислал файл]"

#: Публичные константы заглушек документа (для тестов и документации).
DOCUMENT_UNCONFIGURED_TEXT = (
    "[Пользователь прислал файл «файл»; распознавание документов не настроено]"
)
DOCUMENT_FAILED_TEXT = "[Пользователь прислал файл «файл»; текст распознать не удалось]"
DOCUMENT_UNSUPPORTED_TEXT = (
    "[Пользователь прислал файл «файл»; формат не поддерживается для OCR]"
)


def _document_stub(filename: str, reason: str) -> str:
    """Заглушка для входящего документа с его именем (или «файл»)."""
    name = str(filename or "").strip() or "файл"
    return f"[Пользователь прислал файл «{name}»; {reason}]"


def _document_ocr_supported(filename: str, content_type: str) -> bool:
    """Поддерживает ли DeepSeek OCR API этот тип/расширение файла."""
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime in _DOCUMENT_OCR_CONTENT_TYPES:
        return True
    name = str(filename or "").strip().lower()
    base = name.rsplit("/", 1)[-1]
    if "." not in base:
        return False
    return base.rsplit(".", 1)[-1] in _DOCUMENT_OCR_EXTENSIONS

#: Заглушка: зрение включено, но описание получить не удалось.
IMAGE_FAILED_TEXT = (
    "[Пользователь прислал изображение; описание получить не удалось]"
)

#: Заглушка: вспомогательная модель зрения не настроена.
IMAGE_UNCONFIGURED_TEXT = (
    "[Пользователь прислал изображение; просмотр изображений не настроен]"
)

#: Последний резерв рантайма: событие-фото не должно уйти с пустым текстом.
PHOTO_FALLBACK_TEXT = "[Пользователь прислал изображение]"


@runtime_checkable
class VisionDescriber(Protocol):
    """Контракт описания изображения вспомогательной моделью."""

    async def describe(
        self, data: bytes, content_type: str, *, hint: str = ""
    ) -> Optional[str]:
        """Вернуть текстовое описание изображения или ``None`` при сбое."""
        ...


class OpenAIVisionDescriber:
    """Описание изображения через OpenAI-совместимый ``/chat/completions``.

    Тело запроса — одно сообщение пользователя из текстовой инструкции и
    части ``image_url`` с data URL ``data:<content_type>;base64,...``.
    ``Authorization: Bearer <api_key>`` добавляется только если ключ задан.
    Ответ берётся из ``choices[0].message.content``; любой сбой — ``None`` и
    предупреждение без ключа, base64 и содержимого.

    ``reasoning_effort`` (``auxiliary.vision.reasoning_effort``) при непустом
    значении добавляется в тело запроса полем ``"reasoning_effort"``; при
    ``None`` тело запроса остаётся прежним (без этого поля).
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: Optional[str] = None,
        timeout: float = 90.0,
        client: Optional[httpx.AsyncClient] = None,
        max_tokens: int = 400,
        reasoning_effort: Optional[str] = None,
    ) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        self.model = str(model or "")
        self._api_key = api_key
        self.timeout = float(timeout)
        self._client = client
        self._owns_client = client is None
        self.max_tokens = int(max_tokens)
        effort = str(reasoning_effort).strip() if reasoning_effort is not None else ""
        self.reasoning_effort: Optional[str] = effort or None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        """Закрыть HTTP-клиент, если описатель создал его сам."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def _prompt(hint: str) -> str:
        text = VISION_PROMPT
        hint = str(hint or "").strip()
        if hint:
            text = f"{text}\nПодпись/вопрос пользователя: {hint}"
        return text

    async def describe(
        self, data: bytes, content_type: str, *, hint: str = ""
    ) -> Optional[str]:
        """Описать изображение; при любом сбое — ``None`` и warning."""
        if not isinstance(data, (bytes, bytearray)) or not data:
            return None
        if not self.base_url or not self.model:
            log.warning("vision: не задан base_url или модель")
            return None

        mime = str(content_type or "image/jpeg").split(";", 1)[0].strip()
        mime = mime or "image/jpeg"
        try:
            encoded = base64.b64encode(bytes(data)).decode("ascii")
        except Exception as exc:  # noqa: BLE001 — кодирование не роняет ход
            log.warning("vision: изображение не закодировано (%s)", type(exc).__name__)
            return None

        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": self._prompt(hint)},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{encoded}"},
                        },
                    ],
                }
            ],
            "max_tokens": self.max_tokens,
            "temperature": 0.2,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        url = f"{self.base_url}/chat/completions"
        try:
            response = await self._http().post(
                url, json=payload, headers=headers, timeout=self.timeout
            )
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            log.warning("vision: сбой запроса (%s)", type(exc).__name__)
            return None
        except Exception as exc:  # noqa: BLE001 — зрение не роняет ход
            log.warning("vision: сбой запроса (%s)", type(exc).__name__)
            return None

        if response.status_code != 200:
            log.warning("vision: HTTP %s", response.status_code)
            return None
        try:
            body = response.json()
        except (ValueError, TypeError):
            log.warning("vision: ответ не JSON")
            return None
        if not isinstance(body, dict):
            log.warning("vision: неожиданный формат ответа")
            return None

        content = self._extract_content(body)
        if not content:
            log.warning("vision: пустое описание в ответе")
            return None
        return content

    @staticmethod
    def _extract_content(body: dict[str, Any]) -> Optional[str]:
        """Текст ответа из ``choices[0].message.content`` (строка или части)."""
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        first = choices[0]
        if not isinstance(first, dict):
            return None
        message = first.get("message")
        if not isinstance(message, dict):
            return None
        content = message.get("content")
        if isinstance(content, str):
            return content.strip() or None
        if isinstance(content, list):
            pieces: list[str] = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    pieces.append(part["text"])
            joined = "".join(pieces).strip()
            return joined or None
        return None


class MediaIngest:
    """Приём входящего фото: скачать вложение → текст события с описанием.

    ``describer=None`` — зрение не настроено: событие всё равно получает
    непустую заглушку, чтобы ход не падал на пустом prompt. Тип события
    остаётся ``PHOTO`` (подменяется только текст через
    ``dataclasses.replace``).

    С 0.21.0 опционально подключается OCR (``ocr`` + ``ocr_config``): для
    фото сначала пробуется распознавание текста; если текста достаточно
    (``min_text_chars``), событие получает блок
    ``[Текст на изображении: ...]`` и описатель не вызывается. При пустом
    результате/сбое и ``fallback_vision`` используется прежний путь
    ``auxiliary.vision``. При ``ocr=None`` поведение 0.20.0 сохраняется
    байт-в-байт.
    """

    def __init__(
        self,
        describer: Optional[VisionDescriber] = None,
        *,
        timeout: float = 30.0,
        ocr: Optional[Any] = None,
        ocr_config: Optional[Any] = None,
    ) -> None:
        self.describer = describer
        self.timeout = float(timeout)
        self.ocr = ocr
        self.ocr_config = ocr_config

    async def ingest(self, adapter: Any, event: Any) -> Any:
        """Вернуть событие с текстом-описанием изображения/файла (или заглушкой)."""
        message_type = getattr(event, "message_type", None)
        kind = getattr(message_type, "value", message_type)
        if kind not in (MessageType.PHOTO.value, MessageType.DOCUMENT.value):
            return event
        attachments = list(getattr(event, "attachments", None) or [])
        if not attachments:
            return event

        caption = str(getattr(event, "text", "") or "").strip()
        if kind == MessageType.DOCUMENT.value:
            return await self._ingest_document(
                adapter, event, attachments[0], caption
            )
        if self.ocr is None:
            return await self._ingest_vision_only(adapter, event, attachments[0], caption)

        downloaded = await self._download(adapter, attachments[0])
        if downloaded is None:
            return self._with_block(event, caption, IMAGE_FAILED_TEXT)
        payload, content_type, filename = downloaded

        ocr_text = await self._recognize(payload, filename, content_type, caption)
        if ocr_text and len(ocr_text) >= self._min_text_chars():
            return self._with_block(
                event, caption, f"{OCR_TEXT_PREFIX}{ocr_text}]"
            )

        if self._fallback_vision() and self.describer is not None:
            description = await self._describe(payload, content_type, caption)
            if description:
                return self._with_block(event, caption, f"{IMAGE_PREFIX}{description}]")
        return self._with_block(event, caption, IMAGE_FAILED_TEXT)

    async def _ingest_document(
        self, adapter: Any, event: Any, attachment: str, caption: str
    ) -> Any:
        """Входящий документ: скачать → OCR → ``[Текст из файла: ...]``.

        Описатель изображений для документов не вызывается: при выключенном
        OCR или неподдерживаемом формате событие получает непустую заглушку.
        """
        if self.ocr is None:
            return self._with_block(
                event, caption, _document_stub("", _DOCUMENT_NO_OCR_REASON)
            )
        downloaded = await self._download(adapter, attachment, kind="document")
        if downloaded is None:
            return self._with_block(event, caption, DOCUMENT_FETCH_FAILED_TEXT)
        payload, content_type, filename = downloaded
        if not _document_ocr_supported(filename, content_type):
            return self._with_block(
                event,
                caption,
                _document_stub(filename, _DOCUMENT_UNSUPPORTED_REASON),
            )
        ocr_text = await self._recognize(payload, filename, content_type, caption)
        if ocr_text and len(ocr_text) >= self._min_text_chars():
            return self._with_block(
                event, caption, f"{OCR_FILE_TEXT_PREFIX}{ocr_text}]"
            )
        return self._with_block(
            event, caption, _document_stub(filename, _DOCUMENT_FAILED_REASON)
        )

    async def _ingest_vision_only(
        self, adapter: Any, event: Any, attachment: str, caption: str
    ) -> Any:
        """Путь 0.20.0 без OCR — байт-в-байт прежнее поведение."""
        if self.describer is None:
            return self._with_block(event, caption, IMAGE_UNCONFIGURED_TEXT)
        data = await self._fetch(adapter, attachment)
        if data is None:
            return self._with_block(event, caption, IMAGE_FAILED_TEXT)
        payload, content_type = data
        description = await self._describe(payload, content_type, caption)
        if description:
            return self._with_block(event, caption, f"{IMAGE_PREFIX}{description}]")
        return self._with_block(event, caption, IMAGE_FAILED_TEXT)

    def _min_text_chars(self) -> int:
        value = getattr(self.ocr_config, "min_text_chars", 20)
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 20

    def _fallback_vision(self) -> bool:
        value = getattr(self.ocr_config, "fallback_vision", True)
        return True if value is None else bool(value)

    def _ocr_purpose(self, hint: str) -> str:
        """Режим OCR: из конфига; таблица/структура в подписи → rich_layout."""
        purpose = "text_recognition"
        if self.ocr_config is not None:
            configured = getattr(self.ocr_config, "purpose", None)
            if isinstance(configured, str) and configured.strip():
                purpose = configured.strip()
        if hint and _OCR_LAYOUT_HINT_RE.search(hint):
            return "rich_layout_recognition"
        return purpose

    async def _call_ocr(
        self,
        data: bytes,
        filename: str,
        content_type: str,
        purpose: str,
    ) -> Optional[str]:
        """Один вызов OCR с таймаутом ``timeout_s + 5``; сбой — warning и ``None``."""
        try:
            base_timeout = float(getattr(self.ocr_config, "timeout_s", 180.0) or 180.0)
        except (TypeError, ValueError):
            base_timeout = 180.0
        try:
            result = await asyncio.wait_for(
                self.ocr.recognize(
                    data,
                    filename=filename,
                    content_type=content_type,
                    purpose=purpose,
                ),
                timeout=base_timeout + 5.0,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            log.warning("media ingest: OCR не уложился в таймаут")
            return None
        except Exception as exc:  # noqa: BLE001 — OCR не роняет ход
            log.warning("media ingest: OCR не получен (%s)", type(exc).__name__)
            return None
        text = getattr(result, "text", None)
        if not isinstance(text, str):
            return None
        return text.strip() or None

    async def _recognize(
        self, data: bytes, filename: str, content_type: str, hint: str
    ) -> Optional[str]:
        """Текст от OCR; при пустом rich_layout — один повтор text_recognition."""
        purpose = self._ocr_purpose(hint)
        text = await self._call_ocr(data, filename, content_type, purpose)
        min_chars = self._min_text_chars()
        if purpose == "rich_layout_recognition" and (
            not text or len(text) < min_chars
        ):
            log.info(
                "media ingest: rich_layout дал мало текста — повтор text_recognition"
            )
            fallback_text = await self._call_ocr(
                data, filename, content_type, "text_recognition"
            )
            if fallback_text and len(fallback_text) >= min_chars:
                return fallback_text
            if fallback_text and (not text or len(fallback_text) > len(text)):
                return fallback_text
        return text

    async def _download(
        self, adapter: Any, attachment: str, *, kind: str = "photo"
    ) -> Optional[tuple[bytes, str, str]]:
        """Скачать первое вложение: данные, content-type и имя файла."""
        default_ct = "image/jpeg" if kind == "photo" else ""
        fetched_meta = await self._fetch_raw(
            adapter, attachment, default_content_type=default_ct
        )
        if fetched_meta is None:
            return None
        fetched, raw, content_type = fetched_meta
        filename = str(getattr(fetched, "filename", "") or "").strip()
        if not filename:
            ext = _OCR_CONTENT_EXTENSIONS.get(
                content_type.split(";", 1)[0].strip().lower()
            )
            prefix = "file" if kind == "document" else "photo"
            filename = f"{prefix}.{ext}" if ext else f"{prefix}.bin"
        return raw, content_type, filename

    async def _fetch_raw(
        self,
        adapter: Any,
        attachment: str,
        *,
        default_content_type: str = "image/jpeg",
    ) -> Optional[tuple[Any, bytes, str]]:
        fetch = getattr(adapter, "fetch_attachment", None)
        if not callable(fetch):
            log.warning("media ingest: адаптер не умеет скачивать вложения")
            return None
        try:
            fetched = await fetch(attachment)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — вложение не роняет ход
            log.warning("media ingest: загрузка вложения не удалась (%s)", type(exc).__name__)
            return None
        if fetched is None:
            return None
        raw = getattr(fetched, "data", None)
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            log.warning("media ingest: пустое вложение")
            return None
        content_type = str(getattr(fetched, "content_type", "") or "")
        if not content_type:
            content_type = default_content_type
        return fetched, bytes(raw), content_type

    async def _fetch(
        self, adapter: Any, attachment: str
    ) -> Optional[tuple[bytes, str]]:
        """Скачать первое вложение; сбой — warning и ``None``."""
        meta = await self._fetch_raw(adapter, attachment)
        if meta is None:
            return None
        _fetched, raw, content_type = meta
        return raw, content_type

    async def _describe(
        self, data: bytes, content_type: str, hint: str
    ) -> Optional[str]:
        """Описание с таймаутом; сбой — warning и ``None``."""
        try:
            result = await asyncio.wait_for(
                self.describer.describe(data, content_type, hint=hint),
                timeout=self.timeout,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            log.warning("media ingest: описание изображения не уложилось в таймаут")
            return None
        except Exception as exc:  # noqa: BLE001 — зрение не роняет ход
            log.warning("media ingest: описание не получено (%s)", type(exc).__name__)
            return None
        if not isinstance(result, str):
            return None
        return result.strip() or None

    @staticmethod
    def _with_block(event: Any, caption: str, block: str) -> Any:
        new_text = f"{caption}\n\n{block}" if caption else block
        return replace(event, text=new_text)

"""Движок OCR через DeepSeek OCR API (``POST {base_url}/tools/ocr``).

Запрос — ``multipart/form-data`` с обязательными полями ``file`` и
``purpose`` (``text_recognition`` | ``rich_layout_recognition``) и заголовком
``Authorization: Bearer <DEEPSEEK_API_KEY>``. Ответ 200 — JSON с
``pages[].text``, ``page_count``, ``id``; ошибка может прийти и внутри 200 в
поле ``error`` (после начала распознавания).

Сбой (сеть, HTTP, таймаут, нет ключа, пустой ответ, превышен лимит) — ``None``
и предупреждение без ключа API, байтов файла и текста страниц. Транзиентные
сбои (429/500/503/504, сеть/таймаут и транзиентные сообщения ``error``)
повторяются с backoff; 400/402/408/413 и нерешаемые сообщения — нет.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Optional

import httpx

from prokop.logging_setup import get_logger
from prokop.ocr.config import DEFAULT_BASE_URL, DEFAULT_PURPOSE, PURPOSES
from prokop.security.redact import mask_text

log = get_logger("ocr.engine")

#: HTTP-статусы, которые считаются транзиентными (повторяются).
TRANSIENT_STATUSES = frozenset({429, 500, 503, 504})

#: Задержки backoff между попытками (секунды); последняя повторяется.
RETRY_DELAYS = (1.0, 3.0)

#: Транзиентные фрагменты сообщений ``error`` (в нижнем регистре).
_TRANSIENT_MESSAGES = (
    "temporarily unavailable",
    "internal server error",
    "gateway_timeout_error",
    "service unavailable",
)

#: Нерешаемые фрагменты сообщений ``error`` (в нижнем регистре): ретрай не поможет.
_FATAL_MESSAGES = (
    "did not finish in time",
    "did not finish within",
)

#: Content-type по расширению имени файла.
CONTENT_TYPES: dict[str, str] = {
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

#: Теги разметки rich_layout: <|ref|>…<|/ref|>, <|box|>…<|/box|>.
_REF_RE = re.compile(r"<\|ref\|>(.*?)<\|/ref\|>", re.DOTALL)
_BOX_RE = re.compile(r"<\|box\|>.*?<\|/box\|>", re.DOTALL)
_TAG_RE = re.compile(r"<\|[^<>\n]{0,64}\|>")
_SPACES_RE = re.compile(r"[ \t]+")
_MANY_NEWLINES_RE = re.compile(r"\n{3,}")

#: Недопустимые символы в имени файла части multipart.
_UNSAFE_FILENAME_RE = re.compile(r'[\r\n"\\/]+')


@dataclass
class OcrResult:
    """Результат распознавания одной загрузки."""

    text: str
    pages: tuple[str, ...]
    purpose: str
    page_count: int
    truncated: bool = False
    id: str = ""


def guess_content_type(filename: str) -> str:
    """Content-type по расширению имени файла (иначе octet-stream)."""
    name = str(filename or "").strip().lower()
    for ext, ctype in CONTENT_TYPES.items():
        if name.endswith(ext):
            return ctype
    return "application/octet-stream"


def strip_layout_tokens(text: str) -> str:
    """Убрать разметку rich_layout, оставив текст.

    ``<|ref|>X<|/ref|>`` → ``X``; блок ``<|box|>[[...]]<|/box|>`` и любые
    оставшиеся ``<|...|>``-теги удаляются. Обычный текст с угловыми скобками
    (``a < b``, ``<tag>``) не затрагивается. Пробелы и пустые строки
    нормализуются без склейки абзацев и строк таблиц.
    """
    if not isinstance(text, str) or not text:
        return ""
    out = _BOX_RE.sub("", text)
    out = _REF_RE.sub(lambda match: match.group(1), out)
    out = _TAG_RE.sub("", out)
    lines: list[str] = []
    for line in out.splitlines():
        lines.append(_SPACES_RE.sub(" ", line).strip())
    out = "\n".join(lines)
    out = _MANY_NEWLINES_RE.sub("\n\n", out)
    return out.strip()


def truncate_pages(pages: Iterable[str], limit: int) -> list[str]:
    """Усечь страницы так, чтобы их склейка через ``\n\n`` укладывалась в лимит.

    Полные страницы сохраняются, пока хватает места; следующая обрезается
    с ``…``; оставшиеся отбрасываются. Суммарная длина строк страниц и
    разделителей не превышает ``limit``.
    """
    budget = max(1, int(limit))
    result: list[str] = []
    used = 0
    for raw in pages:
        page = str(raw or "")
        if not page:
            continue
        sep = 2 if result else 0
        if used + sep + len(page) <= budget:
            result.append(page)
            used += sep + len(page)
            continue
        remaining = budget - used - sep
        if remaining <= 0:
            break
        if remaining == 1:
            result.append("…")
            break
        piece = page[: remaining - 1].rstrip() + "…"
        if len(piece) > remaining:
            piece = piece[:remaining]
        result.append(piece)
        break
    return result


def _safe_filename(filename: str) -> str:
    """Безопасное имя файла части multipart (без CR/LF/кавычек/путей)."""
    name = _UNSAFE_FILENAME_RE.sub("", str(filename or "")).strip()
    if not name or name in (".", ".."):
        return "file"
    return name


class DeepSeekOcrEngine:
    """Распознавание файлов через DeepSeek OCR API."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        api_key: Optional[str] = None,
        api_key_env: str = "DEEPSEEK_API_KEY",
        timeout: float = 180.0,
        purpose: str = DEFAULT_PURPOSE,
        max_chars: int = 12_000,
        max_file_bytes: int = 100 * 1024 * 1024,
        client: Optional[httpx.AsyncClient] = None,
        retries: int = 2,
        sleep: Optional[Callable[[float], Awaitable[Any]]] = None,
    ) -> None:
        self.base_url = str(base_url or DEFAULT_BASE_URL).rstrip("/")
        self._api_key = api_key
        self.api_key_env = str(api_key_env or "DEEPSEEK_API_KEY")
        self.timeout = float(timeout)
        self.purpose = str(purpose or DEFAULT_PURPOSE)
        self.max_chars = int(max_chars)
        self.max_file_bytes = int(max_file_bytes)
        self.retries = max(0, int(retries))
        self._client = client
        self._owns_client = client is None
        self._sleep = sleep or asyncio.sleep

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=False
            )
        return self._client

    async def aclose(self) -> None:
        """Закрыть HTTP-клиент, только если движок создал его сам."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _resolve_key(self) -> str:
        value = self._api_key
        if not value:
            value = os.environ.get(self.api_key_env)
        return str(value or "").strip()

    async def _backoff(self, retry_index: int) -> None:
        delay = RETRY_DELAYS[min(retry_index, len(RETRY_DELAYS) - 1)]
        try:
            await self._sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — сбой sleep не роняет движок
            pass

    @staticmethod
    def _safe_error_detail(body: dict[str, Any], key: str) -> str:
        """Безопасное описание ``error`` из ответа 200 (без ключа/сырого тела)."""
        error = body.get("error")
        if not isinstance(error, dict):
            return ""
        parts: list[str] = []
        code = error.get("code")
        if isinstance(code, str) and code.strip():
            parts.append(code.strip()[:64])
        etype = error.get("type")
        if isinstance(etype, str) and etype.strip():
            parts.append(etype.strip()[:64])
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            text = message.strip()
            if key:
                text = text.replace(key, "***")
            text = mask_text(text)
            text = _SPACES_RE.sub(" ", text)
            parts.append(text[:200])
        return " | ".join(parts)

    @staticmethod
    def _transient_error_message(detail: str) -> bool:
        lower = detail.lower()
        if any(marker in lower for marker in _FATAL_MESSAGES):
            return False
        return any(marker in lower for marker in _TRANSIENT_MESSAGES)

    async def recognize(
        self,
        data: bytes,
        *,
        filename: str = "image.webp",
        content_type: Optional[str] = None,
        purpose: Optional[str] = None,
    ) -> Optional[OcrResult]:
        """Распознать файл; при любом сбое — ``None`` и предупреждение."""
        if not isinstance(data, (bytes, bytearray)) or not data:
            log.warning("ocr: пустые данные файла")
            return None
        payload = bytes(data)
        if len(payload) > self.max_file_bytes:
            log.warning(
                "ocr: файл больше лимита (bytes=%d limit=%d)",
                len(payload),
                self.max_file_bytes,
            )
            return None

        key = self._resolve_key()
        if not key:
            log.warning("ocr: нет ключа API (переменная %s)", self.api_key_env)
            return None

        eff_purpose = str(purpose or self.purpose or DEFAULT_PURPOSE).strip().lower()
        if eff_purpose not in PURPOSES:
            log.warning("ocr: неизвестный режим распознавания")
            return None

        safe_name = _safe_filename(filename or "image.webp")
        ctype = str(content_type or "").split(";", 1)[0].strip()
        if not ctype:
            ctype = guess_content_type(safe_name)
        url = f"{self.base_url}/tools/ocr"

        attempts = self.retries + 1
        for attempt in range(attempts):
            has_next = attempt < attempts - 1
            transport = None
            try:
                response = await self._http().post(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                    files={"file": (safe_name, payload, ctype)},
                    data={"purpose": eff_purpose},
                    timeout=self.timeout,
                )
            except asyncio.CancelledError:
                raise
            except (httpx.TimeoutException, httpx.HTTPError) as exc:
                transport = f"ocr: сбой запроса ({type(exc).__name__})"
            except Exception as exc:  # noqa: BLE001 — движок не роняет ход
                log.warning("ocr: сбой запроса (%s)", type(exc).__name__)
                return None
            if transport is not None:
                log.warning("%s", transport)
                if has_next:
                    await self._backoff(attempt)
                    continue
                return None

            status = response.status_code
            if status == 200:
                try:
                    body = json.loads(response.text)
                except (ValueError, TypeError):
                    log.warning("ocr: ответ не JSON (status=200)")
                    return None
                if not isinstance(body, dict):
                    log.warning("ocr: неожиданный формат ответа (status=200)")
                    return None
                if body.get("error"):
                    detail = self._safe_error_detail(body, key)
                    transient = self._transient_error_message(detail)
                    log.warning(
                        "ocr: ошибка в ответе (status=200, transient=%s%s)",
                        transient,
                        f", detail={detail}" if detail else "",
                    )
                    if transient and has_next:
                        await self._backoff(attempt)
                        continue
                    return None
                return self._parse_body(body, eff_purpose)

            if status in TRANSIENT_STATUSES:
                log.warning("ocr: HTTP %s (transient)", status)
                if has_next:
                    await self._backoff(attempt)
                    continue
                return None

            log.warning("ocr: HTTP %s", status)
            return None

        return None

    def _parse_body(self, body: dict[str, Any], purpose: str) -> Optional[OcrResult]:
        """Разобрать успешное тело 200 в :class:`OcrResult`."""
        raw_pages = body.get("pages")
        pages: list[str] = []
        if isinstance(raw_pages, list):
            for item in raw_pages:
                if isinstance(item, dict):
                    value = item.get("text")
                    pages.append(value if isinstance(value, str) else "")
                elif isinstance(item, str):
                    pages.append(item)
                else:
                    pages.append("")

        if purpose == "rich_layout_recognition":
            pages = [strip_layout_tokens(page) for page in pages]
        text = "\n\n".join(pages)
        if not text.strip():
            log.warning("ocr: пустой текст в ответе")
            return None

        truncated = False
        limit = max(1, int(self.max_chars))
        if len(text) > limit:
            truncated = True
            text = text[: limit - 1].rstrip() + "…"
            if len(text) > limit:
                text = text[:limit]
            pages = truncate_pages(pages, limit)

        page_count_raw = body.get("page_count")
        try:
            page_count = int(page_count_raw) if page_count_raw else len(pages)
        except (TypeError, ValueError):
            page_count = len(pages)
        if page_count <= 0:
            page_count = len(pages)

        return OcrResult(
            text=text,
            pages=tuple(pages),
            purpose=purpose,
            page_count=page_count,
            truncated=truncated,
            id=str(body.get("id") or ""),
        )

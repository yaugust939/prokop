"""Инструмент ``ocr_recognize`` (набор ``ocr``): распознать текст с файла.

Работает через DeepSeek OCR API (секция ``ocr`` профиля, ``ocr.enabled:
true``). Путь — только внутри рабочей области (``workspace_root()``), без
``..`` и NUL; файл существует, является обычным файлом, не секретный и не
больше ``ocr.max_file_bytes``.

Контракт ответа — JSON-строка:

- успех: ``{"ok": true, "purpose": "...", "page_count": N, "text": "...",
  "pages": [...], "truncated": false}``;
- ошибка: ``{"error": "..."}`` (исключения наружу не выходят).

Секреты и содержимое файла в логи не попадают.
"""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
from typing import Any, Optional

from prokop.config import ConfigError, config_path
from prokop.logging_setup import get_logger
from prokop.ocr import (
    DeepSeekOcrEngine,
    OcrConfig,
    guess_content_type,
    ocr_config_from_dict,
    truncate_pages,
)
from prokop.security.redact import mask_text
from prokop.tools.command import workspace_root
from prokop.tools.registry import ToolRegistry, get_registry, register

log = get_logger("tools.ocr_tool")

#: Имя набора инструментов.
TOOLSET = "ocr"

#: Имя инструмента.
TOOL_NAME = "ocr_recognize"

#: Лимит результата инструмента (символы).
RESULT_LIMIT = 250_000

#: Допустимые режимы распознавания.
PURPOSES = ("text_recognition", "rich_layout_recognition")

#: Потолок ``max_chars`` для аргумента инструмента.
MAX_CHARS_LIMIT = 200_000

#: Имена файлов, которые не распознаются (секреты и ключи).
SECRET_NAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_ed25519",
        "auth.json",
        "credentials",
        "kubeconfig",
    }
)

#: Маркеры в имени файла, которые считаются секретом.
SECRET_MARKERS = ("secret", "password", "passwd")

OCR_RECOGNIZE_SCHEMA: dict[str, Any] = {
    "description": (
        "Распознать текст с изображения (PNG/JPEG/WebP/...) или документа "
        "(PDF/DOCX/PPTX) через DeepSeek OCR API. Возвращает извлечённый текст "
        "по страницам. Требует ocr.enabled: true; путь — внутри рабочей "
        "области; секретные файлы и файлы больше лимита не отправляются."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Путь к существующему файлу внутри рабочей области "
                    "(относительный — от корня рабочего пространства)."
                ),
            },
            "purpose": {
                "type": "string",
                "enum": list(PURPOSES),
                "description": (
                    "Режим распознавания: text_recognition (текст) или "
                    "rich_layout_recognition (разметка/таблицы)."
                ),
            },
            "max_chars": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_CHARS_LIMIT,
                "description": "Максимум символов текста в результате.",
            },
        },
        "required": ["path"],
    },
}


class OcrFileError(Exception):
    """Файл не прошёл локальные ограничения OCR."""


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _is_secret_name(name: str) -> bool:
    lower = (name or "").lower()
    if not lower:
        return False
    if lower in SECRET_NAMES or lower.startswith(".env."):
        return True
    if lower.startswith(("id_rsa.", "id_ed25519.")):
        return True
    return any(marker in lower for marker in SECRET_MARKERS)


def resolve_file(path: Any) -> Path:
    """Проверить путь и вернуть абсолютный путь файла внутри рабочей области."""
    if not isinstance(path, str):
        raise OcrFileError("path должен быть строкой")
    text = path.strip()
    if not text:
        raise OcrFileError("path не задан")
    if "\x00" in text:
        raise OcrFileError("путь вне рабочей области: NUL в пути")
    if ".." in Path(text).parts:
        raise OcrFileError("путь вне рабочей области: «..» запрещён")

    root = workspace_root()
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError) as exc:
        raise OcrFileError("путь вне рабочей области") from exc
    if resolved != root and root not in resolved.parents:
        raise OcrFileError("путь вне рабочей области")
    from prokop.home import is_foreign_profile_path

    if is_foreign_profile_path(resolved):
        raise OcrFileError("файл другого профиля недоступен")
    if not resolved.exists():
        raise OcrFileError("файл не найден")
    if not resolved.is_file():
        raise OcrFileError("путь не является обычным файлом")
    if _is_secret_name(resolved.name):
        raise OcrFileError("секретный файл не распознаётся")
    return resolved


def load_ocr_config() -> OcrConfig:
    """Прочитать секцию ``ocr`` из ``config.yaml`` активного профиля.

    Читается каждый вызов (без глобального состояния), как у инструмента
    документов; строгий разбор — :func:`ocr_config_from_dict`.
    """
    try:
        import yaml

        from prokop.home import home_dir

        path = config_path(home_dir())
        if not path.exists():
            return OcrConfig()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 — конфигурация недоступна
        raise ConfigError(
            f"не удалось прочитать конфигурацию профиля: {mask_text(str(exc))}"
        )
    section = data.get("ocr") if isinstance(data, dict) else None
    return ocr_config_from_dict(section)


def _make_engine(
    cfg: OcrConfig, *, api_key: str, purpose: str, max_chars: int
) -> Any:
    """Создать движок OCR по конфигурации (тесты подменяют)."""
    return DeepSeekOcrEngine(
        base_url=cfg.base_url,
        api_key=api_key,
        api_key_env=cfg.api_key_env,
        timeout=cfg.timeout_s,
        purpose=purpose,
        max_chars=max_chars,
        max_file_bytes=cfg.max_file_bytes,
    )


async def handle_ocr_recognize(
    args: Optional[dict[str, Any]] = None, **kwargs: Any
) -> str:
    """Обработчик ``ocr_recognize``: JSON-строка результата или ошибки."""
    payload: dict[str, Any] = {}
    if isinstance(args, dict):
        payload.update(args)
    elif args is not None:
        return _error("ocr_recognize: аргументы должны быть объектом")
    payload.update(kwargs)

    try:
        raw_path = payload.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return _error("ocr_recognize: path обязателен")

        cfg = load_ocr_config()
        if not cfg.enabled:
            return _error("OCR выключен: ocr.enabled: false")

        raw_purpose = payload.get("purpose")
        purpose = cfg.purpose
        if raw_purpose is not None and raw_purpose != "":
            if not isinstance(raw_purpose, str):
                return _error(
                    "ocr_recognize: purpose должен быть text_recognition или "
                    "rich_layout_recognition"
                )
            candidate = raw_purpose.strip().lower()
            if candidate not in PURPOSES:
                return _error(
                    "ocr_recognize: purpose должен быть text_recognition или "
                    "rich_layout_recognition"
                )
            purpose = candidate

        raw_max = payload.get("max_chars")
        max_chars = cfg.max_chars
        if raw_max is not None and raw_max != "":
            if (
                isinstance(raw_max, bool)
                or not isinstance(raw_max, int)
                or raw_max < 1
                or raw_max > MAX_CHARS_LIMIT
            ):
                return _error(
                    f"ocr_recognize: max_chars должен быть целым числом 1..{MAX_CHARS_LIMIT}"
                )
            max_chars = raw_max

        resolved = resolve_file(raw_path)
        try:
            size = resolved.stat().st_size
        except OSError:
            return _error("файл недоступен")
        if size > cfg.max_file_bytes:
            return _error(
                f"файл больше лимита OCR ({cfg.max_file_bytes} байт)"
            )
        try:
            data = resolved.read_bytes()
        except OSError:
            return _error("файл недоступен")

        api_key = str(os.environ.get(cfg.api_key_env) or "").strip()
        if not api_key:
            return _error(
                f"нет ключа OCR: задайте переменную окружения {cfg.api_key_env}"
            )

        engine = _make_engine(
            cfg, api_key=api_key, purpose=purpose, max_chars=max_chars
        )
        try:
            result = await engine.recognize(
                data,
                filename=resolved.name,
                content_type=guess_content_type(resolved.name),
                purpose=purpose,
            )
        finally:
            aclose = getattr(engine, "aclose", None)
            if callable(aclose):
                try:
                    closed = aclose()
                    if inspect.isawaitable(closed):
                        await closed
                except Exception:  # noqa: BLE001 — закрытие не роняет вызов
                    pass
    except OcrFileError as exc:
        message = mask_text(str(exc))
        log.warning("ocr_recognize error=%s", message)
        return _error(message)
    except ConfigError as exc:
        message = mask_text(str(exc))
        log.warning("ocr_recognize config error=%s", message)
        return _error(message)
    except Exception as exc:  # noqa: BLE001 — исключение не выходит в цикл хода
        log.warning("ocr_recognize error=%s", type(exc).__name__)
        return _error(f"ocr_recognize: внутренняя ошибка ({type(exc).__name__})")

    if result is None:
        return _error(
            "OCR не вернул текст (ошибка, пустой ответ или превышен лимит)"
        )

    pages = list(getattr(result, "pages", ()) or ())
    text = str(getattr(result, "text", "") or "")
    truncated = bool(getattr(result, "truncated", False))
    if truncated and pages:
        joined_len = sum(len(str(page or "")) for page in pages) + 2 * max(
            0, len(pages) - 1
        )
        if joined_len > max_chars:
            pages = truncate_pages([str(page or "") for page in pages], max_chars)
    response = {
        "ok": True,
        "purpose": str(getattr(result, "purpose", purpose) or purpose),
        "page_count": int(getattr(result, "page_count", len(pages)) or 0),
        "text": text,
        "pages": pages,
        "truncated": truncated,
    }
    log.info(
        "ocr_recognize purpose=%s pages=%d chars=%d truncated=%s",
        response["purpose"],
        response["page_count"],
        len(text),
        response["truncated"],
    )
    return json.dumps(response, ensure_ascii=False)


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать ``ocr_recognize`` в реестре (идемпотентно)."""
    reg = registry or get_registry()
    if reg.get(TOOL_NAME) is not None:
        return
    register(
        TOOL_NAME,
        TOOLSET,
        OCR_RECOGNIZE_SCHEMA,
        handle_ocr_recognize,
        result_limit=RESULT_LIMIT,
        registry=reg,
    )


register_tools()

"""Инструмент ``document_create`` (набор ``documents``).

Создаёт файл документа HTML/PDF/DOCX из Markdown в рабочем пространстве
(``PROKOP_WORKSPACE`` / текущий каталог) через :func:`build_document` с
``restrict_to_workspace=True``. Возвращает JSON-строку:

- успех: ``{"ok": true, "path": "<абс. путь>", "format", "template",
  "sections": N, "pages": N|null, "bytes": N}``;
- ошибка: ``{"error": "..."}`` (исключения наружу не выходят).

Тяжёлые библиотеки (ReportLab, python-docx) на верхнем уровне модуля не
импортируются — они подключаются лениво при рендере PDF/DOCX. Шрифт для PDF
берётся из секции ``documents.font_path`` профиля (YAML читается напрямую,
как в :mod:`prokop.web.tools`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from prokop.documents.build import build_document
from prokop.documents.model import DocumentError
from prokop.logging_setup import get_logger
from prokop.security.redact import mask_text
from prokop.tools.registry import ToolRegistry, get_registry, register

log = get_logger("documents.tool")

#: Имя набора инструментов.
TOOLSET = "documents"

#: Имя инструмента.
TOOL_NAME = "document_create"

#: Допустимые значения аргументов (совпадают с enum схемы).
FORMATS = ("html", "pdf", "docx")
TEMPLATE_NAMES = ("report", "spec", "guide")
LANGS = ("ru", "en")

#: Максимальная длина заголовка (символы).
TITLE_MAX_LENGTH = 200

#: Лимит результата инструмента (символы).
RESULT_LIMIT = 4000

DOCUMENT_CREATE_SCHEMA: dict[str, Any] = {
    "description": (
        "Создать документ из Markdown (заголовки 1–3, списки, таблицы, код) "
        "в файл HTML, PDF или DOCX с единым оформлением шаблона. Путь вывода "
        "должен находиться внутри рабочего пространства; существующий файл "
        "перезаписывается. Возвращает абсолютный путь, число разделов, "
        "страниц (для PDF) и байт."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "markdown": {
                "type": "string",
                "description": "Исходный текст в лёгкой разметке Markdown.",
            },
            "out_path": {
                "type": "string",
                "description": (
                    "Путь результата внутри рабочего пространства; расширение "
                    "должно соответствовать формату (.html/.pdf/.docx)."
                ),
            },
            "format": {
                "type": "string",
                "enum": list(FORMATS),
                "description": "Формат результата: html | pdf | docx.",
            },
            "template": {
                "type": "string",
                "enum": list(TEMPLATE_NAMES),
                "default": "report",
                "description": "Шаблон оформления: report | spec | guide.",
            },
            "title": {
                "type": "string",
                "minLength": 1,
                "maxLength": TITLE_MAX_LENGTH,
                "description": "Заголовок документа на титульном листе (1..200).",
            },
            "author": {
                "type": "string",
                "default": "",
                "description": "Автор документа (титульный лист).",
            },
            "date": {
                "type": "string",
                "default": "",
                "description": "Дата документа; пустая — сегодня (YYYY-MM-DD).",
            },
            "version": {
                "type": "string",
                "default": "",
                "description": "Версия документа.",
            },
            "lang": {
                "type": "string",
                "enum": list(LANGS),
                "default": "ru",
                "description": "Язык подписей: ru | en.",
            },
        },
        "required": ["markdown", "out_path", "format", "title"],
    },
}


def load_documents_font_path() -> Optional[str]:
    """Прочитать ``documents.font_path`` из ``config.yaml`` активного профиля."""
    try:
        import yaml

        from prokop.config import config_path
        from prokop.home import home_dir

        path = config_path(home_dir())
        if not path.exists():
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 — нет конфигурации/недоступна: автопоиск шрифта
        return None
    if not isinstance(data, dict):
        return None
    section = data.get("documents")
    if not isinstance(section, dict):
        return None
    value = section.get("font_path")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def handle_document_create(
    args: Optional[dict[str, Any]] = None, **kwargs: Any
) -> str:
    """Обработчик ``document_create``: JSON-строка результата или ошибки.

    Принимает либо словарь аргументов позиционно (``handle_document_create({...})``),
    либо именованные аргументы (так вызывает диспетчер инструментов).
    """
    payload: dict[str, Any] = {}
    if isinstance(args, dict):
        payload.update(args)
    elif args is not None:
        return _error("document_create: аргументы должны быть объектом")
    payload.update(kwargs)

    try:
        markdown = payload.get("markdown")
        if not isinstance(markdown, str) or not markdown.strip():
            return _error("document_create: markdown должен быть непустой строкой")
        out_path = payload.get("out_path")
        if not isinstance(out_path, str) or not out_path.strip():
            return _error("document_create: out_path обязателен")
        fmt = payload.get("format")
        if not isinstance(fmt, str) or fmt.strip().lower() not in FORMATS:
            return _error(
                "document_create: format должен быть одним из html, pdf, docx"
            )
        template = payload.get("template", "report")
        if template is None or template == "":
            template = "report"
        if not isinstance(template, str) or template not in TEMPLATE_NAMES:
            return _error(
                "document_create: template должен быть одним из report, spec, guide"
            )
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            return _error("document_create: title должен быть непустой строкой 1..200")
        if len(title.strip()) > TITLE_MAX_LENGTH:
            return _error(
                f"document_create: title длиннее {TITLE_MAX_LENGTH} символов"
            )
        lang = payload.get("lang", "ru")
        if lang is None or lang == "":
            lang = "ru"
        if not isinstance(lang, str) or lang not in LANGS:
            return _error("document_create: lang должен быть ru или en")
        author = _as_text(payload.get("author", ""))
        date = _as_text(payload.get("date", ""))
        version = _as_text(payload.get("version", ""))

        result = build_document(
            markdown,
            fmt=fmt.strip().lower(),
            template=template,
            title=title.strip(),
            author=author,
            date=date,
            version=version,
            lang=lang,
            out_path=out_path.strip(),
            font_path=load_documents_font_path(),
            restrict_to_workspace=True,
        )
    except DocumentError as exc:
        message = mask_text(str(exc))
        log.warning("document_create error=%s", message)
        return _error(message)
    except Exception as exc:  # noqa: BLE001 — исключение не выходит в цикл хода
        log.warning("document_create error=%s", type(exc).__name__)
        return _error(f"document_create: внутренняя ошибка ({type(exc).__name__})")

    response = {
        "ok": True,
        "path": str(result.path),
        "format": result.format,
        "template": result.template,
        "sections": result.sections,
        "pages": result.pages,
        "bytes": result.bytes,
    }
    log.info(
        "document_create format=%s template=%s sections=%d pages=%s bytes=%d",
        result.format,
        result.template,
        result.sections,
        result.pages,
        result.bytes,
    )
    return json.dumps(response, ensure_ascii=False)


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать ``document_create`` (идемпотентно)."""
    reg = registry or get_registry()
    if reg.get(TOOL_NAME) is not None:
        return
    register(
        TOOL_NAME,
        TOOLSET,
        DOCUMENT_CREATE_SCHEMA,
        handle_document_create,
        result_limit=RESULT_LIMIT,
        registry=reg,
    )


register_tools()
